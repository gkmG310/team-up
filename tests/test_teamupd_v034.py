"""Comprehensive Murphy's-law tests for Team Up v0.3.4:
- Read-Only Multi-End Adversarial Review Committee (reviewCommittee)
- Option A Turbo Auto-Review Gate (>=2 cards OR >=3 files OR >=150 lines)
- Fail-closed committee aggregation, diff fingerprint staleness, and rework feedback injection
- HTTP routes: POST /api/reviews/run, POST /api/reviews/rework, accept override guard
- Frontend workbench.js real Node.js VM execution for review panel & browser desktop notifications
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from teamupd import DEPLOYMENT_ID, VERSION
from teamupd.review_committee import (
    aggregate_committee_verdict,
    build_review_brief,
    build_rework_plan_from_review,
    compute_diff_fingerprint,
    parse_reviewer_verdict,
    run_review_committee,
    should_auto_review_turbo,
)
from teamupd.runtime import LocalWorktreeRuntime
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpHTTPServer
from teamupd.store import TeamUpStore
from teamupd.workers import HostCliInfo, WorkerRunOutcome


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "src" / "auth.py").write_text("def check_token(t: str) -> bool:\n    return bool(t)\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


class _FakeQuotaBridge:
    def __init__(self, scores: dict[str, float] | None = None) -> None:
        self._scores = scores or {}

    def role_quota_score(self, role: str) -> float:
        return float(self._scores.get(role, 80.0))

    def get_quota_pools(self, force_refresh: bool = False, roles=None) -> dict:
        return {"ok": True, "pools": {}, "bindings": {}, "cache": {"stale": False}}

    def get_cached_quota_pools(self) -> dict:
        return {"ok": True, "pools": {}, "bindings": {}, "cache": {"stale": False}}

    def get_models(self, force_refresh: bool = False, defaults=None) -> dict:
        return {"ok": True, "roles": {}}


class TestV034ReviewCommitteeUnit(unittest.TestCase):
    def test_option_a_turbo_auto_review_thresholds(self) -> None:
        # Single card, 1 file, 10 lines -> False (turbo merges directly)
        small = {
            "baseCommit": "aaa",
            "cards": [{
                "cardId": "c1", "status": "passed", "commitSha": "bbb",
                "delivery": {"diffStats": {"files": 1, "insertions": 6, "deletions": 4, "changedPaths": ["src/app.py"]}},
            }],
        }
        trig, meta = should_auto_review_turbo(small)
        self.assertFalse(trig)
        self.assertEqual(meta["totalCards"], 1)
        self.assertEqual(meta["totalFiles"], 1)
        self.assertEqual(meta["totalLines"], 10)

        # 2 cards (even 1 line each) -> True
        multi = {
            "baseCommit": "aaa",
            "cards": [
                {"cardId": "c1", "status": "passed", "commitSha": "b1", "delivery": {"diffStats": {"files": 1, "insertions": 1, "deletions": 0}}},
                {"cardId": "c2", "status": "passed", "commitSha": "b2", "delivery": {"diffStats": {"files": 1, "insertions": 1, "deletions": 0}}},
            ],
        }
        trig_m, meta_m = should_auto_review_turbo(multi)
        self.assertTrue(trig_m)
        self.assertIn("multi_card:2", meta_m["reasons"])

        # 1 card, 3 files -> True
        three_files = {
            "baseCommit": "aaa",
            "cards": [{
                "cardId": "c1", "status": "passed", "commitSha": "b1",
                "delivery": {"diffStats": {"files": 3, "insertions": 10, "deletions": 5}},
            }],
        }
        trig_f, meta_f = should_auto_review_turbo(three_files)
        self.assertTrue(trig_f)
        self.assertIn("files:3", meta_f["reasons"])

        # 1 card, 1 file, 150 lines -> True
        big_lines = {
            "baseCommit": "aaa",
            "cards": [{
                "cardId": "c1", "status": "passed", "commitSha": "b1",
                "delivery": {"diffStats": {"files": 1, "insertions": 120, "deletions": 30}},
            }],
        }
        trig_l, meta_l = should_auto_review_turbo(big_lines)
        self.assertTrue(trig_l)
        self.assertIn("lines:150", meta_l["reasons"])

    def test_verdict_parsing_consistency_and_fail_closed_aggregation(self) -> None:
        # Prose + trailing JSON rejected
        self.assertIsNone(
            parse_reviewer_verdict(
                'Looks fine overall! {"verdict":"pass","summary":"ok","findings":[]}',
                role="codex", lens_key="correctness", lens_title="正确性",
            )
        )

        # Blocker finding inside 'pass' promotes to 'blocker'; traversal & .env stripped from file
        parsed = parse_reviewer_verdict(
            json.dumps({
                "verdict": "pass",
                "summary": "looks mostly ok",
                "findings": [
                    {"severity": "p0", "file": "src/auth.py", "line": 2, "summary": "empty token accepted", "suggestion": "strip whitespace"},
                    {"severity": "concern", "file": "../outside.py", "line": 1, "summary": "traversal path test"},
                    {"severity": "info", "file": ".env", "line": 1, "summary": "sensitive filename stripped"},
                ],
            }),
            role="codex",
            lens_key="correctness",
            lens_title="正确性",
            card_changed_map={"c2": ["src/auth.py"]},
            card_allowed_map={"c2": ["src/auth.py"]},
        )
        assert parsed is not None
        self.assertEqual(parsed["verdict"], "blocker")
        self.assertEqual(parsed["findings"][0]["severity"], "blocker")
        self.assertEqual(parsed["findings"][0]["cardId"], "c2")
        self.assertEqual(parsed["findings"][0]["line"], 2)
        self.assertEqual(parsed["findings"][1]["file"], "")
        self.assertEqual(parsed["findings"][2]["file"], "")

        # Empty findings with verdict='blocker' synthesizes actionable blocker finding
        synth = parse_reviewer_verdict(
            '{"verdict":"blocker","summary":"SQL injection in query builder","findings":[]}',
            role="antigravity", lens_key="security_regression", lens_title="安全",
        )
        assert synth is not None
        self.assertEqual(synth["verdict"], "blocker")
        self.assertEqual(len(synth["findings"]), 1)
        self.assertEqual(synth["findings"][0]["severity"], "blocker")

        # Codex R1 P1-1: verdict='blocker' with non-empty concern-only findings MUST stay blocker (both parser & aggregator)
        concern_only_blocker = parse_reviewer_verdict(
            json.dumps({
                "verdict": "blocker",
                "summary": "overall unsafe design",
                "findings": [{"severity": "concern", "file": "src/app.py", "line": 1, "summary": "missing bounds check"}],
            }),
            role="codex", lens_key="correctness", lens_title="正确性",
        )
        assert concern_only_blocker is not None
        self.assertEqual(concern_only_blocker["verdict"], "blocker")
        self.assertTrue(any(f["severity"] == "blocker" for f in concern_only_blocker["findings"]))
        agg_direct_blocker = aggregate_committee_verdict(
            [{
                "role": "codex", "lens": "correctness", "lensLabel": "正确性",
                "status": "completed", "verdict": "blocker",
                "findings": [{"role": "codex", "severity": "concern", "file": "src/app.py", "summary": "only concern"}],
                "summary": "blocking overall",
            }],
            task_ref="TASK-11111111", mode="advisor", diff_fingerprint="fp1", triggered_by="manual", expected_reviewers=1,
        )
        self.assertEqual(agg_direct_blocker["verdict"], "blocker")
        self.assertTrue(agg_direct_blocker["blocksRelease"])
        self.assertGreaterEqual(agg_direct_blocker["blockerCount"], 1)

        # Codex R2 P1-1: 12 info notes followed by 13th explicit blocker with top-level 'pass'
        # MUST evaluate severity BEFORE display cap, promote to blocker, and keep the blocker visible!
        overcap_findings = [{"severity": "info", "file": "src/app.py", "line": i + 1, "summary": f"note {i}"} for i in range(12)]
        overcap_findings.append({"severity": "blocker", "file": "src/auth.py", "line": 2, "summary": "13th finding auth bypass"})
        parsed_overcap = parse_reviewer_verdict(
            json.dumps({"verdict": "pass", "summary": "mostly ok", "findings": overcap_findings}),
            role="codex", lens_key="security_regression", lens_title="安全",
        )
        assert parsed_overcap is not None
        self.assertEqual(parsed_overcap["verdict"], "blocker")
        self.assertEqual(len(parsed_overcap["findings"]), 12)
        self.assertEqual(parsed_overcap["findings"][0]["severity"], "blocker")
        self.assertIn("13th finding auth bypass", parsed_overcap["findings"][0]["summary"])
        agg_overcap = aggregate_committee_verdict(
            [{"role": "codex", "lens": "security_regression", "lensLabel": "安全", "status": "completed", **parsed_overcap}],
            task_ref="TASK-OVERCAP1", mode="advisor", diff_fingerprint="fp1", triggered_by="manual", expected_reviewers=1,
        )
        self.assertEqual(agg_overcap["verdict"], "blocker")
        self.assertTrue(agg_overcap["blocksRelease"])
        self.assertGreaterEqual(agg_overcap["blockerCount"], 1)

        # Codex R3 P1: Blocker entry with empty summary (with or without suggestion) under top-level 'pass'
        # MUST NOT be dropped; must preserve severity, synthesize usable text, and aggregate to blocksRelease=True!
        empty_sum_parsed = parse_reviewer_verdict(
            json.dumps({
                "verdict": "pass",
                "summary": "looks fine",
                "findings": [
                    {"severity": "blocker", "file": "src/auth.py", "line": 2, "summary": "", "suggestion": "reject empty token"},
                    {"severity": "blocker", "file": "src/app.py", "line": 1, "summary": "", "suggestion": ""},
                ],
            }),
            role="codex", lens_key="security_regression", lens_title="安全",
        )
        assert empty_sum_parsed is not None
        self.assertEqual(empty_sum_parsed["verdict"], "blocker")
        self.assertEqual(len(empty_sum_parsed["findings"]), 2)
        self.assertEqual(empty_sum_parsed["findings"][0]["severity"], "blocker")
        self.assertIn("reject empty token", empty_sum_parsed["findings"][0]["summary"])
        self.assertEqual(empty_sum_parsed["findings"][1]["severity"], "blocker")
        self.assertIn("src/app.py:1", empty_sum_parsed["findings"][1]["summary"])
        agg_empty_sum = aggregate_committee_verdict(
            [{"role": "codex", "lens": "security_regression", "lensLabel": "安全", "status": "completed", **empty_sum_parsed}],
            task_ref="TASK-EMPTYSUM", mode="advisor", diff_fingerprint="fp1", triggered_by="manual", expected_reviewers=1,
        )
        self.assertEqual(agg_empty_sum["verdict"], "blocker")
        self.assertTrue(agg_empty_sum["blocksRelease"])
        self.assertEqual(agg_empty_sum["blockerCount"], 2)

        # Partial committee non-timeout failure (1 pass + 1 error) still fails closed
        agg_partial_err = aggregate_committee_verdict(
            [
                {"role": "codex", "lens": "correctness", "lensLabel": "正确性", "status": "completed", "verdict": "pass", "findings": [], "summary": "ok"},
                {"role": "antigravity", "lens": "security_regression", "lensLabel": "安全", "status": "error", "verdict": "blocker", "findings": [], "summary": "error"},
            ],
            task_ref="TASK-11111111", mode="committee", diff_fingerprint="fp1", triggered_by="manual", expected_reviewers=2,
        )
        self.assertTrue(agg_partial_err["blocksRelease"])
        self.assertTrue(agg_partial_err["incomplete"])
        self.assertNotEqual(agg_partial_err["verdict"], "pass")

        # v0.8.4 single-reviewer timeout degrade (1 pass + 1 timed_out) degrades without blocking
        agg_partial_timeout = aggregate_committee_verdict(
            [
                {"role": "codex", "lens": "correctness", "lensLabel": "正确性", "status": "completed", "verdict": "pass", "findings": [], "summary": "ok"},
                {"role": "antigravity", "lens": "security_regression", "lensLabel": "安全", "status": "timed_out", "verdict": "blocker", "findings": [], "summary": "timeout"},
            ],
            task_ref="TASK-11111111", mode="committee", diff_fingerprint="fp1", triggered_by="manual", expected_reviewers=2,
        )
        self.assertFalse(agg_partial_timeout["blocksRelease"])
        self.assertTrue(agg_partial_timeout["timeoutDegraded"])
        self.assertTrue(agg_partial_timeout["incomplete"])

        # Degraded single reviewer explicitly flagged when only 1 role ran in committee mode
        agg_single = aggregate_committee_verdict(
            [
                {"role": "codex", "lens": "correctness", "lensLabel": "正确性", "status": "completed", "verdict": "pass", "findings": [], "summary": "ok"},
            ],
            task_ref="TASK-11111111", mode="committee", diff_fingerprint="fp1", triggered_by="manual", expected_reviewers=1,
        )
        self.assertFalse(agg_single["blocksRelease"])
        self.assertEqual(agg_single["verdict"], "pass")
        self.assertTrue(agg_single["degradedSingleReviewer"])

    def test_build_review_brief_redacts_secrets_gates_oversized_and_flags_oos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = _init_git_repo(repo)
            (repo / ".env").write_text("TOKEN=initial\n", encoding="utf-8")
            (repo / "src" / "huge.py").write_text(("a = 1\n" * 360000) + "TAIL = 'old'\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add env and huge"], cwd=repo, check=True, capture_output=True)
            base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

            rt = LocalWorktreeRuntime(cache_dir=root / "cache")
            h = rt.prepare_worktree(repo, base, root / "wt", "teamup/test/revbrief")
            (h.worktree_dir / ".env").write_text("TOKEN=leaked_env_value_999\n", encoding="utf-8")
            (h.worktree_dir / "src" / "app.py").write_text(
                'def add(a: int, b: int) -> int:\n    SECRET_KEY = """\nmultiline_secret_77777\n"""\n    return a + b\n',
                encoding="utf-8",
            )
            (h.worktree_dir / "src" / "huge.py").write_text(("a = 1\n" * 360000) + "TAIL = 'new'\n", encoding="utf-8")
            (h.worktree_dir / "src" / "auth.py").write_text("def check_token(t: str) -> bool:\n    return True\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=h.worktree_dir, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "card commit"], cwd=h.worktree_dir, check=True, capture_output=True)
            sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=h.worktree_dir, check=True, capture_output=True, text=True).stdout.strip()

            detail = {
                "taskRef": "TASK-AAAABBBB",
                "title": "Review Brief Safety",
                "scope": "Test redaction and scope",
                "baseCommit": base,
                "cards": [{
                    "cardId": "c1",
                    "title": "Edit app",
                    "summary": "Update add",
                    "assignedRole": "opencode",
                    "status": "passed",
                    "paths": ["src/app.py", "src/huge.py", ".env"],
                    "commitSha": sha,
                    "delivery": {"verifyPassedCount": 1},
                }],
            }
            brief, meta = build_review_brief(detail, repo)
            self.assertNotIn("leaked_env_value_999", brief)
            self.assertNotIn("multiline_secret_77777", brief)
            self.assertNotIn(str(repo), brief)
            self.assertIn("exceeds 2048 KiB inspection limit", brief)
            self.assertIn(("c1", "src/auth.py"), meta["outOfScope"])
            self.assertEqual(meta["diffFingerprint"], compute_diff_fingerprint(detail))

            # Run committee with mocked headless process verifying EXACT run_headless_process signature (A#1),
            # isolated temp workspace, use_default_desktop=(role=='codex'), and real parse_worker_output 4-tuple!
            observed_cwds: list[Path] = []
            observed_roles: list[str] = []

            def _fake_headless(
                argv,
                workspace,
                *,
                timeout,
                stall_timeout,
                no_fs_change_timeout=None,
                output_limit=None,
                env=None,
                use_default_desktop=False,
                ignore_stderr_activity=False,
                on_output=None,
                cancelled=None,
            ):
                observed_cwds.append(Path(workspace))
                is_codex = "codex" in str(argv[0]).lower()
                observed_roles.append("codex" if is_codex else "antigravity")
                self.assertEqual(bool(use_default_desktop), is_codex)
                self.assertTrue(ignore_stderr_activity)
                self.assertTrue((Path(workspace) / "review-brief.md").is_file())
                self.assertNotEqual(Path(workspace).resolve(), repo.resolve())
                if is_codex:
                    payload = json.dumps({
                        "type": "item.completed",
                        "item": {"type": "agent_message", "text": json.dumps({"verdict": "pass", "summary": "logic ok", "findings": []})},
                    }) + '\n{"type":"turn.completed"}\n'
                else:
                    payload = json.dumps({
                        "event": "result",
                        "result": {
                            "status": "SUCCESS",
                            "response": json.dumps({
                                "verdict": "concern",
                                "summary": "minor concern",
                                "findings": [{"severity": "concern", "file": "app/[id]/page.tsx:42", "line": 42, "summary": "missing type check", "suggestion": "validate inputs"}],
                            }),
                        },
                    }) + "\n"
                from types import SimpleNamespace
                return SimpleNamespace(status="exited", exit_code=0, stdout=payload.encode("utf-8"), stderr=b"")

            fake_clis = {
                "codex": HostCliInfo(role="codex", configured=True, exe="codex.exe", status="ready"),
                "antigravity": HostCliInfo(role="antigravity", configured=True, exe="agy.exe", status="ready"),
            }
            with patch("teamupd.review_committee.run_headless_process", side_effect=_fake_headless):
                res = run_review_committee(
                    detail,
                    repo,
                    fake_clis,
                    mode="committee",
                    triggered_by="manual",
                    contract_verifier=lambda c: (True, "ok"),
                )
            self.assertEqual(set(observed_roles), {"codex", "antigravity"})
            self.assertIn("omitted: sensitive filename", brief)
            # Both reviewers actually completed (NOT review_exception!) and Next.js [id] path normalized cleanly (A#8)
            self.assertEqual([r["status"] for r in res["reviewers"]], ["completed", "completed"])
            self.assertTrue(any(f["file"] == "app/[id]/page.tsx" for f in res["findings"]))
            # Out-of-scope file src/auth.py creates a system/scope_gate blocker!
            self.assertEqual(res["verdict"], "blocker")
            self.assertTrue(res["blocksRelease"])
            self.assertTrue(any(f["lens"] == "scope_gate" and f["file"] == "src/auth.py" for f in res["findings"]))
            # Temp dirs cleaned up
            for d in observed_cwds:
                self.assertFalse(d.exists())

            # A#2: Downstream DAG card inheriting upstream commit via prepare_worktree MUST NOT trigger false scope_gate blocker!
            h_up = rt.prepare_worktree(repo, base, root / "wt_up", "teamup/test/dag-up")
            (h_up.worktree_dir / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=h_up.worktree_dir, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "c1 commit"], cwd=h_up.worktree_dir, check=True, capture_output=True)
            sha_up = subprocess.run(["git", "rev-parse", "HEAD"], cwd=h_up.worktree_dir, check=True, capture_output=True, text=True).stdout.strip()

            h_dn = rt.prepare_worktree(repo, base, root / "wt_dn", "teamup/test/dag-dn", upstream_commits=[sha_up])
            (h_dn.worktree_dir / "src" / "auth.py").write_text("def check_token(t: str) -> bool:\n    return len(t) > 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=h_dn.worktree_dir, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "c2 commit"], cwd=h_dn.worktree_dir, check=True, capture_output=True)
            sha_dn = subprocess.run(["git", "rev-parse", "HEAD"], cwd=h_dn.worktree_dir, check=True, capture_output=True, text=True).stdout.strip()

            dag_detail = {
                "taskRef": "TASK-DAG00001", "title": "DAG", "scope": "c1->c2", "baseCommit": base,
                "cards": [
                    {"cardId": "c1", "title": "c1", "summary": "up", "assignedRole": "opencode", "status": "passed", "paths": ["src/app.py"], "commitSha": sha_up},
                    {"cardId": "c2", "title": "c2", "summary": "dn", "assignedRole": "kimicode", "status": "passed", "paths": ["src/auth.py"], "dependsOn": ["c1"], "commitSha": sha_dn},
                ],
            }
            _, dag_meta = build_review_brief(dag_detail, repo)
            self.assertEqual(dag_meta["outOfScope"], [])
            self.assertEqual(dag_meta["cardChangedMap"]["c1"], ["src/app.py"])
            self.assertEqual(dag_meta["cardChangedMap"]["c2"], ["src/auth.py"])

    def test_codex_r1_exit_code_1_failed_blob_read_and_aggregate_diff_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = _init_git_repo(repo)
            rt = LocalWorktreeRuntime(cache_dir=root / "cache")

            # Add + Modify + Delete in one commit to verify legitimate absent sides succeed while failed required reads fail closed
            h = rt.prepare_worktree(repo, base, root / "wt_amd", "teamup/test/amd")
            (h.worktree_dir / "src" / "added.py").write_text("VALUE = 42\n", encoding="utf-8")
            (h.worktree_dir / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 2\n", encoding="utf-8")
            (h.worktree_dir / "src" / "auth.py").unlink()
            subprocess.run(["git", "add", "-A"], cwd=h.worktree_dir, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add mod del"], cwd=h.worktree_dir, check=True, capture_output=True)
            sha_amd = subprocess.run(["git", "rev-parse", "HEAD"], cwd=h.worktree_dir, check=True, capture_output=True, text=True).stdout.strip()

            detail_amd = {
                "taskRef": "TASK-AMD00001", "title": "AMD", "scope": "add mod del", "baseCommit": base,
                "cards": [{
                    "cardId": "c1", "title": "amd", "summary": "amd", "assignedRole": "opencode",
                    "status": "passed", "paths": ["src/added.py", "src/app.py", "src/auth.py"], "commitSha": sha_amd,
                }],
            }
            brief_ok, meta_ok = build_review_brief(detail_amd, repo)
            self.assertIn("VALUE = 42", brief_ok)
            self.assertIn("return a + b + 2", brief_ok)
            self.assertIn("-def check_token", brief_ok)
            self.assertEqual(meta_ok["outOfScope"], [])

            # Codex R1 P1-6: Required blob read failure (git show rc=1) MUST fail closed (ValueError), NOT empty blob!
            from teamupd import review_committee as rc_mod
            real_run_git_bytes = rc_mod._run_git_bytes
            def _fail_show(rp, *args, **kw):
                if args and args[0] == "show":
                    return subprocess.CompletedProcess(["git", *args], 1, b"", b"fatal: corrupt blob")
                return real_run_git_bytes(rp, *args, **kw)
            with patch("teamupd.review_committee._run_git_bytes", side_effect=_fail_show):
                with self.assertRaises(ValueError) as ctx_blob:
                    build_review_brief(detail_amd, repo)
            self.assertEqual(str(ctx_blob.exception), "review_diff_collection_failed")

            # Codex R1 P1-2: Process exit 1 with otherwise parseable final JSON MUST be classified error/blocker!
            from types import SimpleNamespace
            valid_codex_jsonl = (
                json.dumps({
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": json.dumps({"verdict": "pass", "summary": "ok", "findings": []})},
                }) + '\n{"type":"turn.completed"}\n'
            ).encode("utf-8")
            fake_clis = {"codex": HostCliInfo(role="codex", configured=True, exe="codex.exe", status="ready")}
            with patch(
                "teamupd.review_committee.run_headless_process",
                return_value=SimpleNamespace(status="exited", exit_code=1, stdout=valid_codex_jsonl, stderr=b"boom"),
            ):
                res_exit1 = run_review_committee(
                    detail_amd, repo, fake_clis, mode="advisor", contract_verifier=lambda c: (True, "ok"),
                )
            self.assertEqual(res_exit1["reviewers"][0]["status"], "error")
            self.assertEqual(res_exit1["reviewers"][0]["reasonCode"], "review_exit_1")
            self.assertEqual(res_exit1["verdict"], "blocker")
            self.assertTrue(res_exit1["blocksRelease"])
            self.assertTrue(res_exit1["incomplete"])

            # Verified internal early-stop (stdout terminal event + _cancelled() returns True -> status='cancelled') STILL passes
            def _fake_early_stop(argv, workspace, **kw):
                on_out = kw.get("on_output")
                cancelled = kw.get("cancelled")
                if on_out:
                    on_out("stdout", valid_codex_jsonl)
                with patch("teamupd.review_committee.time.monotonic", return_value=time.monotonic() + 10.0):
                    self.assertTrue(cancelled())
                return SimpleNamespace(status="cancelled", exit_code=1, stdout=valid_codex_jsonl, stderr=b"")
            with patch("teamupd.review_committee.run_headless_process", side_effect=_fake_early_stop):
                res_early = run_review_committee(
                    detail_amd, repo, fake_clis, mode="advisor", contract_verifier=lambda c: (True, "ok"),
                )
            self.assertEqual(res_early["reviewers"][0]["status"], "completed")
            self.assertEqual(res_early["verdict"], "pass")
            self.assertFalse(res_early["blocksRelease"])

            # Codex R1 P2-10: 16 committed cards share the 14,000-char aggregate budget (never 16 * 1800 = 28,800!)
            cards_16: list[dict] = []
            for i in range(16):
                hi = rt.prepare_worktree(repo, base, root / f"wt_c{i}", f"teamup/test/card-{i}")
                rel = f"src/mod_{i:02d}.py"
                body = "\n".join(f"LINE_{i}_{j} = {j}  # filler payload for aggregate diff budget check" for j in range(45)) + "\n"
                (hi.worktree_dir / rel).write_text(body, encoding="utf-8")
                if i == 15:
                    # Also slip an out-of-scope file onto the last card to verify scope_gate still runs even when omitted!
                    (hi.worktree_dir / "src" / "sneaky.py").write_text("X = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", "-A"], cwd=hi.worktree_dir, check=True, capture_output=True)
                subprocess.run(["git", "commit", "-m", f"card {i}"], cwd=hi.worktree_dir, check=True, capture_output=True)
                shai = subprocess.run(["git", "rev-parse", "HEAD"], cwd=hi.worktree_dir, check=True, capture_output=True, text=True).stdout.strip()
                cards_16.append({
                    "cardId": f"c{i:02d}", "title": f"Card {i}", "summary": "edit", "assignedRole": "opencode",
                    "status": "passed", "paths": [rel], "commitSha": shai,
                })
            detail_16 = {"taskRef": "TASK-BUDGET16", "title": "16 Cards", "scope": "budget", "baseCommit": base, "cards": cards_16}
            brief_16, meta_16 = build_review_brief(detail_16, repo, max_diff_chars=14_000)
            self.assertLessEqual(meta_16["totalDiffChars"], 14_000)
            self.assertIn(("c15", "src/sneaky.py"), meta_16["outOfScope"])
            # Tight aggregate budget forces omitted cards with explicit accounting AND still catches out-of-scope on c15!
            brief_tight, meta_tight = build_review_brief(detail_16, repo, max_diff_chars=2_400)
            self.assertLessEqual(meta_tight["totalDiffChars"], 2_400)
            self.assertTrue(len(meta_tight["omittedCardIds"]) > 0)
            self.assertIn("Omitted Cards Due to Aggregate Diff Budget", brief_tight)
            self.assertIn(("c15", "src/sneaky.py"), meta_tight["outOfScope"])


class TestV034HttpAndTurboE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.base = _init_git_repo(self.repo)
        self.store = TeamUpStore(self.root / "teamup.sqlite3")
        self.runtime = LocalWorktreeRuntime(cache_dir=self.root / "cache")
        self.proj = self.store.create_project(name="v034-demo", workspace_path=str(self.repo), repo_branch="main")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _http_req(self, port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Origin": f"http://127.0.0.1:{port}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=data,
            method=method,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_http_review_run_blocker_gate_rework_injection_and_override(self) -> None:
        seen_prompts: list[str] = []
        worker_round = {"n": 0}

        def _fake_worker(cli, workspace, prompt, **kw):
            seen_prompts.append(prompt)
            worker_round["n"] += 1
            if worker_round["n"] == 1:
                (Path(workspace) / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b  # bug\n", encoding="utf-8")
            else:
                (Path(workspace) / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return int(a) + int(b)\n", encoding="utf-8")
            return WorkerRunOutcome(
                completed=True, exit_code=0, reason_code="completed",
                summary="done", parsed_completed=True, elapsed_sec=0.2,
            )

        review_call = {"n": 0}
        review_gate = threading.Event()
        review_entered = threading.Event()

        def _fake_review(detail, repo_path, clis, **kw):
            review_call["n"] += 1
            if review_call["n"] == 1:
                review_entered.set()
                review_gate.wait(timeout=5.0)
                return {
                    "taskRef": detail["taskRef"],
                    "mode": kw.get("mode", "committee"),
                    "verdict": "blocker",
                    "blocksRelease": True,
                    "independentReview": True,
                    "advisoryOnly": False,
                    "reviewSource": "local_readonly_committee",
                    "triggeredBy": kw.get("triggered_by", "manual"),
                    "diffFingerprint": detail["diffFingerprint"],
                    "incomplete": False,
                    "degradedSingleReviewer": False,
                    "blockerCount": 1,
                    "concernCount": 0,
                    "summary": "发现 1 项阻断问题",
                    "findings": [{
                        "role": "codex", "lens": "correctness", "lensLabel": "正确性",
                        "severity": "blocker", "file": "src/app.py", "line": 2, "cardId": "c1",
                        "summary": "未做参数整型校验", "suggestion": "改用 int(a) + int(b)",
                    }],
                    "reviewers": [{"role": "codex", "lens": "correctness", "status": "completed", "verdict": "blocker"}],
                }
            return {
                "taskRef": detail["taskRef"],
                "mode": kw.get("mode", "committee"),
                "verdict": "pass",
                "blocksRelease": False,
                "independentReview": True,
                "advisoryOnly": False,
                "reviewSource": "local_readonly_committee",
                "triggeredBy": kw.get("triggered_by", "manual"),
                "diffFingerprint": detail["diffFingerprint"],
                "incomplete": False,
                "degradedSingleReviewer": False,
                "blockerCount": 0,
                "concernCount": 0,
                "summary": "全员通过",
                "findings": [],
                "reviewers": [{"role": "codex", "lens": "correctness", "status": "completed", "verdict": "pass"}],
            }

        clis = {
            "opencode": HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready"),
            "codex": HostCliInfo(role="codex", configured=True, exe="codex.exe", status="ready"),
            "antigravity": HostCliInfo(role="antigravity", configured=True, exe="agy.exe", status="ready"),
        }
        sched = DispatchScheduler(
            self.store, self.runtime, self.root / "data",
            quota_bridge=_FakeQuotaBridge(),
            clis=clis,
            worker_runner=_fake_worker,
            review_runner=_fake_review,
            advisor_contract_verifier=lambda c: (True, "ok"),
        )
        app = TeamUpApp(
            store=self.store, runtime=self.runtime, scheduler=sched,
            quota_bridge=_FakeQuotaBridge(), static_dir=REPO_ROOT / "window" / "kimi_vendor",
            port=0, cli_token="tok",
        )
        httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
        port = httpd.server_address[1]
        app.port = port
        t_http = threading.Thread(target=httpd.serve_forever, daemon=True)
        t_http.start()
        sched.start()
        try:
            run = self.store.create_run(
                project_id=self.proj["project_id"],
                title="Review E2E",
                scope="Update add",
                base_commit=self.base,
                approval_mode="auto",
                cards=[{"cardId": "c1", "title": "Edit app", "summary": "edit", "paths": ["src/app.py"], "eligibleRoles": ["opencode"]}],
            )
            task_ref = run["taskRef"]
            sched.wake()
            for _ in range(80):
                d = self.store.get_run_detail(task_ref)
                if d and d["status"] == "ready_to_accept":
                    break
                time.sleep(0.05)
            self.assertEqual(self.store.get_run_detail(task_ref)["status"], "ready_to_accept")

            # Launch review #1 and verify concurrent duplicate call returns 409 review_already_running
            first_res: dict = {}
            def _run_first():
                first_res["st"], first_res["body"] = self._http_req(port, "POST", "/api/reviews/run", {"task_ref": task_ref, "mode": "committee"})
            th = threading.Thread(target=_run_first)
            th.start()
            self.assertTrue(review_entered.wait(timeout=5.0))
            st_dup, body_dup = self._http_req(port, "POST", "/api/reviews/run", {"task_ref": task_ref, "mode": "committee"})
            self.assertEqual(st_dup, 409)
            self.assertEqual(body_dup["code"], "review_already_running")
            review_gate.set()
            th.join(timeout=10.0)
            self.assertEqual(first_res["st"], 200)
            self.assertEqual(first_res["body"]["verdict"], "blocker")
            self.assertTrue(first_res["body"]["blocksRelease"])

            # Snapshot persists reviewResult with minted reviewId
            st_snap, snap_body = self._http_req(port, "GET", f"/api/snapshot?task_ref={task_ref}")
            self.assertEqual(st_snap, 200)
            self.assertEqual(snap_body["task"]["reviewResult"]["verdict"], "blocker")
            self.assertFalse(snap_body["task"]["reviewResult"]["stale"])
            rev1_id = str(snap_body["task"]["reviewResult"].get("reviewId") or "")
            rev1_fp = str(snap_body["task"]["reviewResult"].get("diffFingerprint") or "")
            self.assertTrue(rev1_id.startswith("rev-"))
            self.assertTrue(rev1_fp)

            # Normal accept AND string "false" override are BOTH blocked by active review blocker (A#11)
            st_acc_blk, acc_blk = self._http_req(port, "POST", f"/api/tasks/{task_ref}/manage", {"action": "accept"})
            self.assertEqual(st_acc_blk, 409)
            self.assertEqual(acc_blk["code"], "review_blocker_requires_override")
            st_acc_str, acc_str = self._http_req(port, "POST", f"/api/tasks/{task_ref}/manage", {"action": "accept", "overrideReviewBlocker": "false"})
            self.assertEqual(st_acc_str, 409)
            self.assertEqual(acc_str["code"], "review_blocker_requires_override")

            # Codex R1 P1-4: Override accept MUST require & verify client-bound reviewId + diffFingerprint
            st_ov_missing, ov_missing = self._http_req(port, "POST", f"/api/tasks/{task_ref}/manage", {"action": "accept", "overrideReviewBlocker": True})
            self.assertEqual(st_ov_missing, 400)
            self.assertEqual(ov_missing["code"], "review_identity_required")
            st_ov_wrong, ov_wrong = self._http_req(port, "POST", f"/api/tasks/{task_ref}/manage", {
                "action": "accept", "overrideReviewBlocker": True,
                "expectedReviewId": "rev-stale-tab", "expectedDiffFingerprint": rev1_fp,
            })
            self.assertEqual(st_ov_wrong, 409)
            self.assertEqual(ov_wrong["code"], "review_identity_mismatch")

            # Codex R1 P1-4 & P2-7: Rework requires review identity AND rejects malformed explicit card_ids
            st_rw_missing, rw_missing = self._http_req(port, "POST", "/api/reviews/rework", {"task_ref": task_ref})
            self.assertEqual(st_rw_missing, 400)
            self.assertEqual(rw_missing["code"], "review_identity_required")
            st_rw_wrong_id, rw_wrong_id = self._http_req(port, "POST", "/api/reviews/rework", {
                "task_ref": task_ref, "expected_review_id": "rev-stale", "expected_diff_fingerprint": rev1_fp,
            })
            self.assertEqual(st_rw_wrong_id, 409)
            self.assertEqual(rw_wrong_id["code"], "review_identity_mismatch")
            for bad_cids in ("c1", None, [], [123], [""]):
                st_mal, mal_body = self._http_req(port, "POST", "/api/reviews/rework", {
                    "task_ref": task_ref, "card_ids": bad_cids,
                    "expected_review_id": rev1_id, "expected_diff_fingerprint": rev1_fp,
                })
                self.assertEqual(st_mal, 400, f"bad_cids={bad_cids!r} got {st_mal} {mal_body}")
                self.assertEqual(mal_body["code"], "invalid_card_ids")

            # A#9: Invalid explicit card_ids fails closed with 409 instead of reworking all cards
            st_bad_rw, bad_rw = self._http_req(port, "POST", "/api/reviews/rework", {
                "task_ref": task_ref, "card_ids": ["nonexistent-card"],
                "expected_review_id": rev1_id, "expected_diff_fingerprint": rev1_fp,
            })
            self.assertEqual(st_bad_rw, 409)
            self.assertEqual(bad_rw["code"], "review_no_rework_targets")

            # A#10: Review telemetry row was persisted with valid schema
            import contextlib as _cl, sqlite3 as _sq
            with _cl.closing(_sq.connect(str(self.store.db_path))) as _c:
                rev_tel_cnt = _c.execute("SELECT COUNT(*) FROM telemetry_events WHERE category = 'review' AND event_name = 'review_committee'").fetchone()[0]
            self.assertGreaterEqual(rev_tel_cnt, 1)

            # One-click rework from review with bound identity injects [REVIEW_COMMITTEE_FEEDBACK] into next worker prompt
            st_rw, rw_body = self._http_req(port, "POST", "/api/reviews/rework", {
                "task_ref": task_ref, "expected_review_id": rev1_id, "expected_diff_fingerprint": rev1_fp,
            })
            self.assertEqual(st_rw, 200, rw_body)
            self.assertEqual(rw_body["reworkedCards"], ["c1"])
            for _ in range(100):
                d = self.store.get_run_detail(task_ref)
                if d and d["status"] == "ready_to_accept" and worker_round["n"] >= 2:
                    break
                time.sleep(0.05)
            self.assertEqual(worker_round["n"], 2)
            self.assertIn("[REVIEW_COMMITTEE_FEEDBACK]", seen_prompts[-1])
            self.assertIn("未做参数整型校验", seen_prompts[-1])
            # Old review cleared upon new commit
            self.assertIsNone(self.store.get_run_detail(task_ref)["reviewResult"])

            # Second review passes -> normal accept succeeds!
            st_rev2, rev2 = self._http_req(port, "POST", "/api/reviews/run", {"task_ref": task_ref, "mode": "advisor"})
            self.assertEqual(st_rev2, 200)
            self.assertEqual(rev2["verdict"], "pass")
            self.assertFalse(rev2["blocksRelease"])

            st_acc, acc_body = self._http_req(port, "POST", f"/api/tasks/{task_ref}/manage", {"action": "accept"})
            self.assertEqual(st_acc, 200, acc_body)
            self.assertEqual(acc_body["state"], "approved")
            self.assertEqual(self.store.get_run_detail(task_ref)["status"], "accepted")

            # Codex R1 P2-8: Accepted task MUST fail 409 run_already_terminal BEFORE invoking _review_runner!
            calls_before_term = review_call["n"]
            st_term, term_body = self._http_req(port, "POST", "/api/reviews/run", {"task_ref": task_ref, "mode": "committee"})
            self.assertEqual(st_term, 409)
            self.assertEqual(term_body["code"], "run_already_terminal")
            self.assertEqual(review_call["n"], calls_before_term)
        finally:
            sched.stop()
            httpd.shutdown()
            httpd.server_close()

    def test_turbo_option_a_skips_small_single_card_and_blocks_multi_card_on_blocker(self) -> None:
        review_calls: list[str] = []
        block_flag = {"block": True}

        def _fake_worker(cli, workspace, prompt, **kw):
            if cli.role == "kimicode":
                (Path(workspace) / "src" / "auth.py").write_text("def check_token(t: str) -> bool:\n    return len(t) > 3\n", encoding="utf-8")
            else:
                (Path(workspace) / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 0\n", encoding="utf-8")
            return WorkerRunOutcome(
                completed=True, exit_code=0, reason_code="completed",
                summary="ok", parsed_completed=True, elapsed_sec=0.1,
            )

        def _fake_review(detail, repo_path, clis, **kw):
            review_calls.append(detail["taskRef"])
            if block_flag["block"]:
                return {
                    "taskRef": detail["taskRef"], "mode": "committee", "verdict": "blocker", "blocksRelease": True,
                    "independentReview": True, "advisoryOnly": False, "reviewSource": "local_readonly_committee",
                    "triggeredBy": kw.get("triggered_by", "turbo_auto_gate"),
                    "diffFingerprint": detail["diffFingerprint"], "blockerCount": 1, "concernCount": 0,
                    "summary": "多卡合入前拦下阻断项",
                    "findings": [{"role": "codex", "lens": "correctness", "severity": "blocker", "file": "src/auth.py", "line": 2, "cardId": "c2", "summary": "too short"}],
                    "reviewers": [{"role": "codex", "lens": "correctness", "status": "completed", "verdict": "blocker"}],
                }
            return {
                "taskRef": detail["taskRef"], "mode": "committee", "verdict": "pass", "blocksRelease": False,
                "independentReview": True, "advisoryOnly": False, "reviewSource": "local_readonly_committee",
                "triggeredBy": kw.get("triggered_by", "turbo_auto_gate"),
                "diffFingerprint": detail["diffFingerprint"], "blockerCount": 0, "concernCount": 0,
                "summary": "通过", "findings": [], "reviewers": [],
            }

        clis = {
            "opencode": HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready"),
            "kimicode": HostCliInfo(role="kimicode", configured=True, exe="kimi.exe", status="ready"),
            "codex": HostCliInfo(role="codex", configured=True, exe="codex.exe", status="ready"),
        }
        sched = DispatchScheduler(
            self.store, self.runtime, self.root / "data_turbo",
            quota_bridge=_FakeQuotaBridge(), clis=clis,
            worker_runner=_fake_worker, review_runner=_fake_review,
            advisor_contract_verifier=lambda c: (True, "ok"),
        )
        sched.start()
        try:
            # 1) Single-card 1-file small edit in turbo -> auto-merges directly with 0 review calls!
            r1 = self.store.create_run(
                project_id=self.proj["project_id"], title="Small Turbo", scope="tiny",
                base_commit=self.base, approval_mode="turbo",
                cards=[{"cardId": "c1", "title": "small", "summary": "small", "paths": ["src/app.py"], "eligibleRoles": ["opencode"]}],
            )
            sched.wake()
            for _ in range(80):
                if self.store.get_run_detail(r1["taskRef"])["status"] == "accepted":
                    break
                time.sleep(0.05)
            self.assertEqual(self.store.get_run_detail(r1["taskRef"])["status"], "accepted")
            self.assertEqual(review_calls, [])

            # 2) Multi-card (2 cards) in turbo -> automatically invokes review committee; blocker pauses auto-merge!
            new_base = self.runtime.resolve_head_commit(self.repo)
            r2 = self.store.create_run(
                project_id=self.proj["project_id"], title="Multi Turbo", scope="two cards",
                base_commit=new_base, approval_mode="turbo",
                cards=[
                    {"cardId": "c1", "title": "c1", "summary": "edit c1", "paths": ["src/app.py"], "eligibleRoles": ["opencode"]},
                    {"cardId": "c2", "title": "c2", "summary": "edit c2", "paths": ["src/auth.py"], "eligibleRoles": ["kimicode"]},
                ],
            )
            sched.wake()
            for _ in range(100):
                d2 = self.store.get_run_detail(r2["taskRef"])
                if d2 and d2["status"] == "ready_to_accept" and d2.get("reviewResult"):
                    break
                time.sleep(0.05)
            d2 = self.store.get_run_detail(r2["taskRef"])
            self.assertEqual(d2["status"], "ready_to_accept")
            self.assertEqual(review_calls, [r2["taskRef"]])
            self.assertTrue(d2["reviewResult"]["blocksRelease"])

            # Explicit manual override with exact review identity accepts and records audit metadata
            d2_rev_id = d2["reviewResult"]["reviewId"]
            d2_fp = d2["diffFingerprint"]
            updated, merge_res, newly = self.store.accept_run_safely(
                r2["taskRef"], self.runtime,
                force_override_review=True,
                expected_review_id=d2_rev_id,
                expected_fingerprint=d2_fp,
                require_override_identity=True,
            )
            self.assertTrue(newly)
            self.assertEqual(updated["status"], "accepted")
            self.assertTrue(merge_res.get("reviewBlockerOverridden"))
            self.assertEqual(merge_res.get("overriddenReviewId"), d2_rev_id)
            self.assertEqual(merge_res.get("overriddenDiffFingerprint"), d2_fp)

            # A#4 & A#5: Reworking upstream card c1 in a passed DAG (c1 -> c2) transitively resets passed c2 to queued,
            # and stale save_run_review_result rejects when cur_fp became empty!
            dag_base = self.runtime.resolve_head_commit(self.repo)
            r3 = self.store.create_run(
                project_id=self.proj["project_id"], title="DAG Rework", scope="c1->c2",
                base_commit=dag_base, approval_mode="auto",
                cards=[
                    {"cardId": "c1", "title": "c1", "summary": "edit c1", "paths": ["src/app.py"], "eligibleRoles": ["opencode"]},
                    {"cardId": "c2", "title": "c2", "summary": "edit c2", "paths": ["src/auth.py"], "dependsOn": ["c1"], "eligibleRoles": ["kimicode"]},
                ],
            )
            sched.wake()
            for _ in range(120):
                d3 = self.store.get_run_detail(r3["taskRef"])
                if d3 and d3["status"] == "ready_to_accept":
                    break
                time.sleep(0.05)
            d3 = self.store.get_run_detail(r3["taskRef"])
            self.assertEqual(d3["status"], "ready_to_accept")
            fp3 = d3["diffFingerprint"]
            self.assertTrue(fp3)
            self.store.save_run_review_result(
                r3["taskRef"],
                {"verdict": "blocker", "blocksRelease": True, "diffFingerprint": fp3, "summary": "fix c1", "findings": [], "reviewers": []},
                expected_fingerprint=fp3,
            )
            # Pause scheduler briefly so we can inspect queued state cleanly right after rework
            sched.stop()
            d3_after, _, _, rw_ids = self.store.rework_cards_from_review(
                r3["taskRef"],
                feedback_by_card={"c1": "[REVIEW_COMMITTEE_FEEDBACK]\nfix c1"},
                expected_review_fingerprint=fp3,
            )
            self.assertEqual(rw_ids, ["c1"])
            cards_by_id = {c["cardId"]: c for c in d3_after["cards"]}
            self.assertEqual(cards_by_id["c1"]["status"], "queued")
            self.assertIsNone(cards_by_id["c1"]["commitSha"])
            # Downstream c2 MUST also be reset to queued with commitSha=None!
            self.assertEqual(cards_by_id["c2"]["status"], "queued")
            self.assertIsNone(cards_by_id["c2"]["commitSha"])
            self.assertEqual(cards_by_id["c2"]["reasonCode"], "upstream_rework_reset")
            # A#5: Saving stale review with fp3 when cur_fp is now "" MUST raise StoreError("review_diff_stale")
            from teamupd.store import StoreError
            with self.assertRaises(StoreError) as ctx_stale:
                self.store.save_run_review_result(
                    r3["taskRef"],
                    {"verdict": "pass", "blocksRelease": False, "diffFingerprint": fp3, "summary": "stale"},
                    expected_fingerprint=fp3,
                )
            self.assertEqual(ctx_stale.exception.code, "review_diff_stale")
        finally:
            sched.stop()

    def test_codex_r1_turbo_zero_reviewers_pauses_and_running_parent_reacquire_conflict(self) -> None:
        from teamupd.store import StoreError

        # Codex R1 P1-3: 2 passed cards in turbo + ZERO configured reviewer CLIs MUST pause auto-merge and emit review_blocked!
        def _fake_worker(cli, workspace, prompt, **kw):
            if cli.role == "kimicode":
                (Path(workspace) / "src" / "auth.py").write_text("def check_token(t: str) -> bool:\n    return len(t) > 5\n", encoding="utf-8")
            else:
                (Path(workspace) / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 3\n", encoding="utf-8")
            return WorkerRunOutcome(
                completed=True, exit_code=0, reason_code="completed",
                summary="ok", parsed_completed=True, elapsed_sec=0.1,
            )

        clis_no_reviewers = {
            "opencode": HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready"),
            "kimicode": HostCliInfo(role="kimicode", configured=True, exe="kimi.exe", status="ready"),
        }
        sched_zero = DispatchScheduler(
            self.store, self.runtime, self.root / "data_zero",
            quota_bridge=_FakeQuotaBridge(), clis=clis_no_reviewers,
            worker_runner=_fake_worker,
        )
        sched_zero.start()
        try:
            r_zero = self.store.create_run(
                project_id=self.proj["project_id"], title="Zero Reviewer Turbo", scope="two cards",
                base_commit=self.base, approval_mode="turbo",
                cards=[
                    {"cardId": "c1", "title": "c1", "summary": "edit c1", "paths": ["src/app.py"], "eligibleRoles": ["opencode"]},
                    {"cardId": "c2", "title": "c2", "summary": "edit c2", "paths": ["src/auth.py"], "eligibleRoles": ["kimicode"]},
                ],
            )
            sched_zero.wake()
            for _ in range(100):
                dz = self.store.get_run_detail(r_zero["taskRef"])
                if dz and dz["status"] in ("ready_to_accept", "accepted"):
                    break
                time.sleep(0.05)
            time.sleep(0.2)
            dz = self.store.get_run_detail(r_zero["taskRef"])
            self.assertEqual(dz["status"], "ready_to_accept")
            evs, _ = self.store.list_events(since=0, project_id=self.proj["project_id"])
            evs = [e for e in evs if e.get("taskId") == r_zero["taskRef"]]
            self.assertTrue(
                any(
                    e.get("kind") == "review_blocked"
                    and (e.get("meta") or {}).get("autoReviewError") == "review_no_configured_reviewer"
                    for e in evs
                ),
                f"Expected review_no_configured_reviewer event, got: {evs}",
            )
            self.store.cancel_run(r_zero["taskRef"], runtime=self.runtime)
        finally:
            sched_zero.stop()

        # Codex R1 P1-5: Running parent Run A with failed card c2 cannot reacquire c2's paths once Run B claims them!
        run_a = self.store.create_run(
            project_id=self.proj["project_id"], title="Run A", scope="a",
            base_commit=self.base, approval_mode="auto",
            cards=[
                {"cardId": "c1", "title": "c1", "summary": "c1", "paths": ["src/app.py"], "eligibleRoles": ["opencode"]},
                {"cardId": "c2", "title": "c2", "summary": "c2", "paths": ["src/auth.py"], "eligibleRoles": ["kimicode"], "maxAttempts": 1},
            ],
        )
        # Claim c1 (stays running) and claim+fail c2 -> Run A remains status='running', while c2 is failed_exhausted
        job_a1 = self.store.claim_next_dispatch(available_roles={"opencode"})
        job_a2 = self.store.claim_next_dispatch(available_roles={"kimicode"})
        self.assertIsNotNone(job_a1)
        self.assertIsNotNone(job_a2)
        self.store.finish_dispatch(
            job_a2["dispatchId"], passed=False, reason_code="failed", exit_code=1, summary="failed",
        )
        # Verify Run A is still running and c2 is failed
        da = self.store.get_run_detail(run_a["taskRef"])
        self.assertEqual(da["status"], "running")

        # Run B is legitimately admitted on src/auth.py because A/c2 is failed!
        run_b = self.store.create_run(
            project_id=self.proj["project_id"], title="Run B", scope="b",
            base_commit=self.base, approval_mode="auto",
            cards=[
                {"cardId": "b1", "title": "b1", "summary": "b1", "paths": ["src/auth.py"], "eligibleRoles": ["kimicode"]},
            ],
        )
        self.assertEqual(run_b["status"], "running")

        # Both retry_card AND rework_cards_from_review on A/c2 MUST reject with active_write_paths_conflict!
        with self.assertRaises(StoreError) as ctx_retry:
            self.store.retry_card(run_a["taskRef"], card_id="c2")
        self.assertEqual(ctx_retry.exception.code, "active_write_paths_conflict")

        with self.assertRaises(StoreError) as ctx_rework:
            self.store.rework_cards_from_review(
                run_a["taskRef"],
                feedback_by_card={"c2": "[REVIEW_COMMITTEE_FEEDBACK]\nfix auth"},
            )
        self.assertEqual(ctx_rework.exception.code, "active_write_paths_conflict")

    def test_codex_r2_ready_move_blocked_project_bound_fp_and_turbo_inflight_resume(self) -> None:
        from teamupd.store import StoreError

        # Codex R2 P1-2: A ready_to_accept task cannot move to Project B (nor reuse Project A's reviewId/fingerprint)
        repo_b = self.root / "repo_b"
        base_b = _init_git_repo(repo_b)
        proj_b = self.store.create_project(name="proj-b", workspace_path=str(repo_b), repo_branch="main")

        def _worker_edit(cli, workspace, prompt, **kw):
            if cli.role == "kimicode":
                (Path(workspace) / "src" / "auth.py").write_text("def check_token(t: str) -> bool:\n    return len(t) > 7\n", encoding="utf-8")
            else:
                (Path(workspace) / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 9\n", encoding="utf-8")
            return WorkerRunOutcome(
                completed=True, exit_code=0, reason_code="completed",
                summary="ok", parsed_completed=True, elapsed_sec=0.1,
            )

        clis_move = {
            "opencode": HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready"),
            "kimicode": HostCliInfo(role="kimicode", configured=True, exe="kimi.exe", status="ready"),
            "codex": HostCliInfo(role="codex", configured=True, exe="codex.exe", status="ready"),
        }
        sched_m = DispatchScheduler(
            self.store, self.runtime, self.root / "data_r2_move",
            quota_bridge=_FakeQuotaBridge(), clis=clis_move, worker_runner=_worker_edit,
            advisor_contract_verifier=lambda c: (True, "ok"),
        )
        sched_m.start()
        try:
            r_mv = self.store.create_run(
                project_id=self.proj["project_id"], title="Move Guard", scope="a",
                base_commit=self.base, approval_mode="auto",
                cards=[{"cardId": "c1", "title": "c1", "summary": "c1", "paths": ["src/app.py"], "eligibleRoles": ["opencode"]}],
            )
            sched_m.wake()
            for _ in range(80):
                d_mv = self.store.get_run_detail(r_mv["taskRef"])
                if d_mv and d_mv["status"] == "ready_to_accept":
                    break
                time.sleep(0.05)
            d_mv = self.store.get_run_detail(r_mv["taskRef"])
            self.assertEqual(d_mv["status"], "ready_to_accept")
            fp_a = d_mv["diffFingerprint"]
            self.assertNotEqual(fp_a, compute_diff_fingerprint({**d_mv, "projectId": proj_b["project_id"]}))
            self.store.save_run_review_result(
                r_mv["taskRef"],
                {"verdict": "blocker", "blocksRelease": True, "diffFingerprint": fp_a, "summary": "blk", "findings": [], "reviewers": []},
                expected_fingerprint=fp_a,
            )
            with self.assertRaises(StoreError) as ctx_mv:
                self.store.update_run_meta(r_mv["taskRef"], action="move", target_project_id=proj_b["project_id"])
            self.assertEqual(ctx_mv.exception.code, "cannot_move_active_task")
            # Once cancelled (terminal), moving to proj_b succeeds AND clears saved review_result_json
            self.store.cancel_run(r_mv["taskRef"], runtime=self.runtime)
            self.store.update_run_meta(r_mv["taskRef"], action="move", target_project_id=proj_b["project_id"])
            self.assertIsNone(self.store.get_run_detail(r_mv["taskRef"])["reviewResult"])
        finally:
            sched_m.stop()

        # Codex R2 P2-3: Turbo task hitting review_already_running resumes and auto-merges once manual pass settles!
        manual_entered = threading.Event()
        manual_release = threading.Event()
        review_calls = {"n": 0}
        merge_calls = {"n": 0}
        real_merge = self.runtime.merge_commits

        def _counting_merge(*args, **kwargs):
            merge_calls["n"] += 1
            return real_merge(*args, **kwargs)

        def _fake_manual_pass(detail, repo_path, clis, **kw):
            review_calls["n"] += 1
            manual_entered.set()
            manual_release.wait(timeout=5.0)
            return {
                "taskRef": detail["taskRef"], "mode": "committee", "verdict": "pass", "blocksRelease": False,
                "independentReview": True, "advisoryOnly": False, "reviewSource": "local_readonly_committee",
                "triggeredBy": kw.get("triggered_by", "manual"),
                "diffFingerprint": detail["diffFingerprint"], "blockerCount": 0, "concernCount": 0,
                "summary": "manual pass", "findings": [], "reviewers": [{"role": "codex", "status": "completed", "verdict": "pass"}],
            }

        sched_res = DispatchScheduler(
            self.store, self.runtime, self.root / "data_r2_resume",
            quota_bridge=_FakeQuotaBridge(), clis=clis_move, worker_runner=_worker_edit,
            review_runner=_fake_manual_pass, advisor_contract_verifier=lambda c: (True, "ok"),
        )
        with patch.object(self.runtime, "merge_commits", side_effect=_counting_merge):
            r_tr = self.store.create_run(
                project_id=self.proj["project_id"], title="Turbo Inflight Resume", scope="two cards",
                base_commit=self.base, approval_mode="turbo",
                cards=[
                    {"cardId": "c1", "title": "c1", "summary": "edit c1", "paths": ["src/app.py"], "eligibleRoles": ["opencode"]},
                    {"cardId": "c2", "title": "c2", "summary": "edit c2", "paths": ["src/auth.py"], "eligibleRoles": ["kimicode"]},
                ],
            )
            # Complete both cards cleanly via runtime commits so task reaches ready_to_accept with 2 passed cards
            job1 = self.store.claim_next_dispatch(available_roles={"opencode"})
            job2 = self.store.claim_next_dispatch(available_roles={"kimicode"})
            assert job1 and job2
            h1 = self.runtime.prepare_worktree(self.repo, self.base, self.root / "wt_tr1", "teamup/test/tr1")
            (h1.worktree_dir / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 11\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=h1.worktree_dir, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "c1"], cwd=h1.worktree_dir, check=True, capture_output=True)
            sha1 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=h1.worktree_dir, check=True, capture_output=True, text=True).stdout.strip()
            h2 = self.runtime.prepare_worktree(self.repo, self.base, self.root / "wt_tr2", "teamup/test/tr2")
            (h2.worktree_dir / "src" / "auth.py").write_text("def check_token(t: str) -> bool:\n    return len(t) > 6\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=h2.worktree_dir, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "c2"], cwd=h2.worktree_dir, check=True, capture_output=True)
            sha2 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=h2.worktree_dir, check=True, capture_output=True, text=True).stdout.strip()
            self.store.finish_dispatch(job1["dispatchId"], passed=True, commit_sha=sha1, summary="c1 ok")
            self.store.finish_dispatch(job2["dispatchId"], passed=True, commit_sha=sha2, summary="c2 ok")
            d_ready = self.store.get_run_detail(r_tr["taskRef"])
            self.assertEqual(d_ready["status"], "ready_to_accept")

            # Start concurrent manual review in background; while it's in flight, turbo gate hits review_already_running
            manual_err: list[Exception] = []
            def _run_manual():
                try:
                    sched_res.run_review_for_task(r_tr["taskRef"], mode="committee", triggered_by="manual")
                except Exception as exc:
                    manual_err.append(exc)
            th_man = threading.Thread(target=_run_manual)
            th_man.start()
            self.assertTrue(manual_entered.wait(timeout=5.0))
            sched_res._maybe_auto_accept_turbo(d_ready)
            # Still ready_to_accept and registered for continuation
            self.assertEqual(self.store.get_run_detail(r_tr["taskRef"])["status"], "ready_to_accept")
            self.assertEqual(merge_calls["n"], 0)
            # Release manual review -> persists pass -> next normal scheduler iteration resumes asynchronously and auto-merges ONCE!
            manual_release.set()
            th_man.join(timeout=5.0)
            self.assertEqual(manual_err, [])
            sched_res._dispatch_available()
            for _ in range(80):
                d_done = self.store.get_run_detail(r_tr["taskRef"])
                if d_done and d_done["status"] == "accepted":
                    break
                time.sleep(0.05)
            d_done = self.store.get_run_detail(r_tr["taskRef"])
            self.assertEqual(d_done["status"], "accepted")
            self.assertEqual(review_calls["n"], 1)
            self.assertEqual(merge_calls["n"], 1)
            # Second normal iteration does not duplicate acceptance
            sched_res._dispatch_available()
            self.assertEqual(merge_calls["n"], 1)

        # Codex R3 P2: Deferred replacement review on Task A runs on a non-blocking background lane so
        # unrelated ready Task B is claimed & started IMMEDIATELY in the same _dispatch_available() call!
        repl_entered = threading.Event()
        repl_release = threading.Event()
        task_b_started = threading.Event()
        repl_base = self.runtime.resolve_head_commit(self.repo)

        def _blocking_repl_review(detail, repo_path, clis, **kw):
            repl_entered.set()
            repl_release.wait(timeout=5.0)
            return {
                "taskRef": detail["taskRef"], "mode": "committee", "verdict": "blocker", "blocksRelease": True,
                "independentReview": True, "advisoryOnly": False, "reviewSource": "local_readonly_committee",
                "triggeredBy": kw.get("triggered_by", "turbo_auto_gate"),
                "diffFingerprint": detail["diffFingerprint"], "blockerCount": 1, "concernCount": 0,
                "summary": "hold A", "findings": [], "reviewers": [{"role": "codex", "status": "completed", "verdict": "blocker"}],
            }

        def _task_b_worker(cli, workspace, prompt, **kw):
            task_b_started.set()
            (Path(workspace) / "src" / "other.py").write_text("OK = True\n", encoding="utf-8")
            return WorkerRunOutcome(
                completed=True, exit_code=0, reason_code="completed",
                summary="b ok", parsed_completed=True, elapsed_sec=0.1,
            )

        sched_nb = DispatchScheduler(
            self.store, self.runtime, self.root / "data_r3_nonblock",
            quota_bridge=_FakeQuotaBridge(), clis=clis_move,
            worker_runner=_task_b_worker, review_runner=_blocking_repl_review,
            advisor_contract_verifier=lambda c: (True, "ok"),
        )
        try:
            r_a = self.store.create_run(
                project_id=self.proj["project_id"], title="Task A Deferred Review", scope="a",
                base_commit=repl_base, approval_mode="turbo",
                cards=[
                    {"cardId": "a1", "title": "a1", "summary": "a1", "paths": ["src/app.py"], "eligibleRoles": ["opencode"]},
                    {"cardId": "a2", "title": "a2", "summary": "a2", "paths": ["src/auth.py"], "eligibleRoles": ["kimicode"]},
                ],
            )
            ja1 = self.store.claim_next_dispatch(available_roles={"opencode"})
            ja2 = self.store.claim_next_dispatch(available_roles={"kimicode"})
            assert ja1 and ja2
            ha1 = self.runtime.prepare_worktree(self.repo, repl_base, self.root / "wt_ra1", "teamup/test/ra1")
            (ha1.worktree_dir / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 21\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=ha1.worktree_dir, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "a1"], cwd=ha1.worktree_dir, check=True, capture_output=True)
            sa1 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ha1.worktree_dir, check=True, capture_output=True, text=True).stdout.strip()
            ha2 = self.runtime.prepare_worktree(self.repo, repl_base, self.root / "wt_ra2", "teamup/test/ra2")
            (ha2.worktree_dir / "src" / "auth.py").write_text("def check_token(t: str) -> bool:\n    return len(t) > 8\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=ha2.worktree_dir, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "a2"], cwd=ha2.worktree_dir, check=True, capture_output=True)
            sa2 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ha2.worktree_dir, check=True, capture_output=True, text=True).stdout.strip()
            self.store.finish_dispatch(ja1["dispatchId"], passed=True, commit_sha=sa1, summary="a1 ok")
            self.store.finish_dispatch(ja2["dispatchId"], passed=True, commit_sha=sa2, summary="a2 ok")

            # Simulate Task A queued in _turbo_resume_refs after a stale manual review released
            with sched_nb._review_locks_guard:
                sched_nb._turbo_resume_refs.add(r_a["taskRef"])

            # Create unrelated ready Task B on non-overlapping path src/other.py
            r_b = self.store.create_run(
                project_id=self.proj["project_id"], title="Task B Unrelated", scope="b",
                base_commit=repl_base, approval_mode="auto",
                cards=[{"cardId": "b1", "title": "b1", "summary": "b1", "paths": ["src/other.py"], "eligibleRoles": ["opencode"]}],
            )
            # One single _dispatch_available() call must spawn Task A's replacement review asynchronously
            # AND immediately claim & start Task B while Task A's reviewer is still blocked!
            sched_nb._dispatch_available()
            self.assertTrue(repl_entered.wait(timeout=3.0))
            self.assertTrue(task_b_started.wait(timeout=3.0), "Unrelated Task B was starved by Task A deferred review!")
            self.assertFalse(repl_release.is_set())
            repl_release.set()
        finally:
            repl_release.set()
            sched_nb.stop()
        # Clean up r_b (daemon stop now keeps interrupted tasks recoverable/queued rather than cancelling them)
        if self.store.get_run_detail(r_b["taskRef"])["status"] == "running":
            self.store.cancel_run(r_b["taskRef"])

        # Codex R4 P2 (backend): _read() pins a single consistent SQLite MVCC snapshot so a concurrent
        # worker handback + review blocker commit between reading runs/tasks and MAX(events.seq) can
        # NEVER produce a mixed (status='running', diffFingerprint='', eventSeq=new_blocker_seq) detail!
        r_snap = self.store.create_run(
            project_id=self.proj["project_id"], title="Consistent Snapshot Read", scope="mvcc",
            base_commit=repl_base, approval_mode="auto",
            cards=[{"cardId": "s1", "title": "s1", "summary": "s1", "paths": ["src/mvcc_probe.py"], "eligibleRoles": ["opencode"]}],
        )
        js1 = self.store.claim_next_dispatch(available_roles={"opencode"})
        assert js1
        hs1 = self.runtime.prepare_worktree(self.repo, repl_base, self.root / "wt_mvcc", "teamup/test/mvcc")
        (hs1.worktree_dir / "src" / "mvcc_probe.py").write_text("MVCC = 33\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=hs1.worktree_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "mvcc"], cwd=hs1.worktree_dir, check=True, capture_output=True)
        sha_s1 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=hs1.worktree_dir, check=True, capture_output=True, text=True).stdout.strip()
        pre_detail = self.store.get_run_detail(r_snap["taskRef"])
        pre_seq = int(pre_detail["eventSeq"])
        self.assertEqual(pre_detail["status"], "running")
        self.assertEqual(pre_detail["diffFingerprint"], "")

        injected = {"done": False}
        blocker_seq = {"val": 0}
        real_compute_fp = __import__("teamupd.review_committee", fromlist=["compute_diff_fingerprint"]).compute_diff_fingerprint

        def _inject_concurrent_commit_before_max_seq(det_arg):
            fp_val = real_compute_fp(det_arg)
            if not injected["done"] and det_arg.get("taskRef") == r_snap["taskRef"]:
                injected["done"] = True
                # Commit handback + blocking review on a separate SQLite connection while reader tx is open!
                self.store.finish_dispatch(js1["dispatchId"], passed=True, commit_sha=sha_s1, summary="s1 ok")
                d_ready_s = self.store.get_run_detail(r_snap["taskRef"])
                saved_s = self.store.save_run_review_result(
                    r_snap["taskRef"],
                    {"verdict": "blocker", "blocksRelease": True, "diffFingerprint": d_ready_s["diffFingerprint"], "summary": "blk", "findings": [], "reviewers": []},
                    expected_fingerprint=d_ready_s["diffFingerprint"],
                )
                blocker_seq["val"] = int(saved_s["reviewResult"]["reviewSeq"])
            return fp_val

        with patch("teamupd.review_committee.compute_diff_fingerprint", side_effect=_inject_concurrent_commit_before_max_seq):
            mid_detail = self.store.get_run_detail(r_snap["taskRef"])
        self.assertTrue(injected["done"])
        self.assertGreater(blocker_seq["val"], pre_seq)
        # Consistent MVCC snapshot: reader saw status='running' & empty fp, so eventSeq MUST still be pre_seq (< blocker_seq)!
        self.assertEqual(mid_detail["status"], "running")
        self.assertEqual(mid_detail["diffFingerprint"], "")
        self.assertIsNone(mid_detail["reviewResult"])
        self.assertEqual(int(mid_detail["eventSeq"]), pre_seq)
        self.assertLess(int(mid_detail["eventSeq"]), blocker_seq["val"])
        # Subsequent fresh read sees both ready_to_accept AND blocker_seq coherently
        after_detail = self.store.get_run_detail(r_snap["taskRef"])
        self.assertEqual(after_detail["status"], "ready_to_accept")
        self.assertEqual(int(after_detail["eventSeq"]), blocker_seq["val"])

    def test_workbench_js_review_panel_and_desktop_notifications_real_vm(self) -> None:
        node_script = r"""
const fs = require('fs');
const vm = require('vm');
const jsPath = process.argv[1];
const code = fs.readFileSync(jsPath, 'utf8');
const catalogCode = fs.readFileSync(require('path').join(require('path').dirname(jsPath), 'workbench-catalog.js'), 'utf8');

function mkEl(tag, id) {
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id: id || '',
    className: '',
    textContent: '',
    innerHTML: '',
    value: '',
    hidden: false,
    disabled: false,
    open: false,
    type: '',
    dataset: {},
    style: { setProperty() {}, removeProperty() {}, getPropertyValue() { return ''; } },
    children: [],
    options: [],
    classList: {
      _s: new Set(),
      add(...a) { a.forEach((x) => this._s.add(x)); },
      remove(...a) { a.forEach((x) => this._s.delete(x)); },
      toggle(x, f) { if (f === undefined) { this._s.has(x) ? this._s.delete(x) : this._s.add(x); } else if (f) this._s.add(x); else this._s.delete(x); },
      contains(x) { return this._s.has(x); },
    },
    append(...nodes) { for (const n of nodes) if (n !== null && n !== undefined) this.children.push(n); },
    appendChild(n) { this.children.push(n); return n; },
    replaceChildren(...nodes) { this.children = []; this.append(...nodes); },
    addEventListener(ev, fn) { if (!this._l) this._l = {}; (this._l[ev] = this._l[ev] || []).push(fn); },
    removeEventListener() {},
    setAttribute() {},
    getAttribute() { return ''; },
    removeAttribute() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    closest() { return null; },
    contains() { return false; },
    remove() {},
    prepend(...nodes) { this.children.unshift(...nodes); },
    focus() {},
    scrollIntoView() {},
    getBoundingClientRect() { return { top: 0, left: 0, width: 100, height: 20 }; },
  };
  return el;
}

const byId = new Map();
const getEl = (id) => { if (!byId.has(id)) byId.set(id, mkEl('div', id)); return byId.get(id); };
const store = new Map([['teamup_desktop_notify_v1', '1']]);
const firedNotifications = [];
function FakeNotification(title, opts) {
  firedNotifications.push({ title, opts });
  this.close = () => {};
}
FakeNotification.permission = 'granted';
FakeNotification.requestPermission = async () => 'granted';

const doc = {
  hidden: false,
  body: mkEl('body'),
  documentElement: mkEl('html'),
  getElementById: getEl,
  createElement: (tag) => mkEl(tag),
  createElementNS: (_ns, tag) => mkEl(tag),
  createDocumentFragment: () => mkEl('fragment'),
  createTextNode: (t) => ({ nodeType: 3, textContent: String(t) }),
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
};

const fetchCalls = [];
const win = {
  document: doc,
  Notification: FakeNotification,
  __FIRED__: firedNotifications,
  __FETCH_CALLS__: fetchCalls,
  localStorage: { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)), removeItem: (k) => store.delete(k) },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  location: { origin: 'http://127.0.0.1:8766', href: 'http://127.0.0.1:8766/', search: '', pathname: '/' },
  history: { replaceState() {}, pushState() {} },
  navigator: { clipboard: { writeText: async () => {} } },
  SANYUAN_SAMPLE: { snapshotAt: '2026-12-12T00:00:00Z', task: { taskId: 'TASK-REV00001', title: 'demo', stage: 'ready_to_accept', leadRole: 'codex' }, agents: [] },
  fetch: async (url, init) => {
    const bodyObj = init && init.body ? JSON.parse(init.body) : null;
    fetchCalls.push({ url: String(url), method: init?.method || 'GET', body: bodyObj });
    if (String(url).includes('/manage')) {
      // Simulate server returning already-accepted clean mergeResult WITHOUT reviewBlockerOverridden!
      return { ok: true, status: 200, json: async () => ({ ok: true, state: 'approved', reapplied: false, mergeResult: { mergedCards: ['c1'] } }), text: async () => '{}' };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true, reworkedCards: ['c1'], projects: [] }), text: async () => '{}' };
  },
  EventSource: function () { this.addEventListener = () => {}; this.close = () => {}; },
  setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
  requestAnimationFrame: (fn) => { if (typeof fn === 'function') fn(); return 0; },
  addEventListener() {}, focus() {},
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  console, AbortSignal, AbortController, URL, URLSearchParams, Intl, Date, Math, JSON, Set, Map, Array, Object, Number, String, Boolean, RegExp, Error, Promise,
};
win.window = win;
win.self = win;

const idx = code.lastIndexOf('})();');
if (idx < 0) throw new Error('IIFE end not found');
const probe = `
  window.__V034_PROBE__ = async function() {
    const task = {
      id: 'TASK-REV00001',
      kind: 'live',
      liveTaskId: 'TASK-REV00001',
      taskRef: 'TASK-REV00001',
      title: 'Review Demo',
      status: 'running',
      archived: false,
      cards: {},
      events: [],
      reviewResult: null,
    };
    // Foreground: should NOT pop OS notification, only log audit
    document.hidden = false;
    const fgFired = maybeSendDesktopNotification('k-fg', 'Foreground', 'body', 'TASK-REV00001');
    // Background: should pop OS notification once, then dedupe second identical key
    document.hidden = true;
    const bgFired1 = maybeSendDesktopNotification('k-bg', 'Background Blocker', 'blocker body', 'TASK-REV00001');
    const bgFired2 = maybeSendDesktopNotification('k-bg', 'Background Blocker', 'blocker body', 'TASK-REV00001');
    // B#1: Replayed historical review_blocked MUST NOT overwrite cleared reviewResult or fire desktop notification!
    const countBeforeReplay = window.__FIRED__.length;
    const replayedIngested = ingestChatRecord(task, {
      id: 'ev-rev-old-replay',
      kind: 'review_blocked',
      replayed: true,
      senderRole: 'codex',
      text: '历史旧阻断（回放）',
      meta: { taskRef: 'TASK-REV00001', mode: 'committee', verdict: 'blocker', blocksRelease: true, diffFingerprint: 'fp-old' },
      ts: '2026-12-11T00:00:00Z',
    });
    const replayPreservedNull = task.reviewResult === null;
    const replayFiredCount = window.__FIRED__.length - countBeforeReplay;

    const ingested = ingestChatRecord(task, {
      id: 'ev-rev-1',
      kind: 'review_blocked',
      senderRole: 'codex',
      text: '发现 1 项阻断问题',
      meta: {
        reviewId: 'rev-live-1',
        taskRef: 'TASK-REV00001',
        mode: 'committee',
        verdict: 'blocker',
        blocksRelease: true,
        reviewSource: 'local_readonly_committee',
        diffFingerprint: 'fp-1',
        findings: [{ role: 'codex', lens: 'correctness', lensLabel: '正确性', severity: 'blocker', file: 'src/app.py', line: 2, summary: 'missing check', suggestion: 'add int()' }],
        reviewers: [{ role: 'codex', lens: 'correctness', status: 'completed', verdict: 'blocker' }],
      },
      ts: '2026-12-12T00:00:02Z',
    });

    // Codex R1 P2-9 & R2 P2-4:
    // (a) Delayed live blocker with mismatched fingerprint is marked stale, retained in history,
    //     does NOT overwrite current fresh reviewResult, and emits 0 desktop notifications!
    // (b) Authoritative ordering on same fingerprint (reviewSeq) suppresses older reviewId & allows newer reviewId.
    // (c) Known empty diffFingerprint ("") + reviewResult=null after rework suppresses delayed old blocker!
    historicalSnapshots.set('TASK-REV00001', {
      snapshotAt: 1000,
      task: {
        id: 'TASK-REV00001', taskId: 'TASK-REV00001', status: 'ready_to_accept', diffFingerprint: 'fp-1',
        reviewResult: { reviewId: 'rev-live-1', reviewSeq: 20, diffFingerprint: 'fp-1', verdict: 'blocker', blocksRelease: true, stale: false },
      },
      agents: [],
    });
    task.reviewResult.reviewSeq = 20;
    const eventsBeforeStale = task.events.length;
    const firedBeforeStale = window.__FIRED__.length;
    ingestChatRecord(task, {
      id: 'ev-rev-delayed-stale',
      seq: 21,
      kind: 'review_blocked',
      senderRole: 'codex',
      text: '延迟到达的旧提交阻断',
      meta: {
        reviewId: 'rev-old-0',
        reviewSeq: 21,
        taskRef: 'TASK-REV00001',
        mode: 'committee',
        verdict: 'blocker',
        blocksRelease: true,
        diffFingerprint: 'fp-0-old',
      },
      ts: '2026-12-12T00:00:03Z',
    });
    const staleFiredCount = window.__FIRED__.length - firedBeforeStale;
    const staleRetainedHistory = task.events.length === eventsBeforeStale + 1 && task.events[task.events.length - 1].stale === true;
    const staleDidNotClobberFresh = task.reviewResult?.reviewId === 'rev-live-1' && task.reviewResult?.diffFingerprint === 'fp-1';

    // Same fingerprint, older reviewSeq=10 MUST be suppressed; newer reviewSeq=30 MUST be accepted!
    const firedBeforeSeq = window.__FIRED__.length;
    ingestChatRecord(task, {
      id: 'ev-rev-samefp-older',
      seq: 10,
      kind: 'review_blocked',
      senderRole: 'codex',
      text: '同指纹更早序号的延迟阻断',
      meta: { reviewId: 'rev-earlier', reviewSeq: 10, taskRef: 'TASK-REV00001', mode: 'committee', verdict: 'blocker', blocksRelease: true, diffFingerprint: 'fp-1' },
      ts: '2026-12-12T00:00:01Z',
    });
    const olderSameFpSuppressed = (window.__FIRED__.length === firedBeforeSeq) && (task.reviewResult?.reviewId === 'rev-live-1');
    ingestChatRecord(task, {
      id: 'ev-rev-samefp-newer',
      seq: 30,
      kind: 'review_blocked',
      senderRole: 'codex',
      text: '同指纹更新序号的真实阻断',
      meta: { reviewId: 'rev-newer', reviewSeq: 30, taskRef: 'TASK-REV00001', mode: 'committee', verdict: 'blocker', blocksRelease: true, diffFingerprint: 'fp-1' },
      ts: '2026-12-12T00:00:05Z',
    });
    const newerSameFpAccepted = (window.__FIRED__.length === firedBeforeSeq + 1) && (task.reviewResult?.reviewId === 'rev-newer');

    // Known empty diffFingerprint ("") + reviewResult=null AFTER rework (snapshot eventSeq=30 >= evSeq=25)
    // MUST suppress delayed old blocker!
    const reworkTask = {
      id: 'TASK-RWEMPTY1', kind: 'live', liveTaskId: 'TASK-RWEMPTY1', taskRef: 'TASK-RWEMPTY1',
      title: 'After Rework', status: 'executing', archived: false, cards: {}, events: [], reviewResult: null,
    };
    historicalSnapshots.set('TASK-RWEMPTY1', {
      snapshotAt: 2000,
      task: { id: 'TASK-RWEMPTY1', taskId: 'TASK-RWEMPTY1', status: 'running', eventSeq: 30, diffFingerprint: '', reviewResult: null },
      agents: [],
    });
    const firedBeforeEmptyFp = window.__FIRED__.length;
    ingestChatRecord(reworkTask, {
      id: 'ev-rev-after-rework-old',
      seq: 25,
      kind: 'review_blocked',
      senderRole: 'codex',
      text: '返工前旧提交的延迟阻断',
      meta: { reviewId: 'rev-pre-rework', reviewSeq: 25, taskRef: 'TASK-RWEMPTY1', mode: 'committee', verdict: 'blocker', blocksRelease: true, diffFingerprint: 'fp-pre-rework' },
      ts: '2026-12-12T00:00:04Z',
    });
    const knownEmptyFpSuppressed = (reworkTask.reviewResult === null)
      && (window.__FIRED__.length === firedBeforeEmptyFp)
      && (reworkTask.events.length === 1 && reworkTask.events[0].stale === true);

    // Codex R3 P2: Pre-handback empty diffFingerprint ("") snapshot (eventSeq=10 < evSeq=25) receiving
    // a genuine NEW live review_blocked for newly committed changes MUST accept it, set stale=false, and fire 1 alert!
    const preHandbackTask = {
      id: 'TASK-PREHND01', kind: 'live', liveTaskId: 'TASK-PREHND01', taskRef: 'TASK-PREHND01',
      title: 'Pre Handback', status: 'executing', archived: false, cards: {}, events: [], reviewResult: null,
    };
    historicalSnapshots.set('TASK-PREHND01', {
      snapshotAt: 2000,
      task: { id: 'TASK-PREHND01', taskId: 'TASK-PREHND01', status: 'running', eventSeq: 10, diffFingerprint: '', reviewResult: null },
      agents: [],
    });
    const firedBeforePreHandback = window.__FIRED__.length;
    ingestChatRecord(preHandbackTask, {
      id: 'ev-rev-fresh-commit',
      seq: 25,
      kind: 'review_blocked',
      senderRole: 'codex',
      text: '新提交命中真实阻断',
      meta: { reviewId: 'rev-fresh-25', reviewSeq: 25, taskRef: 'TASK-PREHND01', mode: 'committee', verdict: 'blocker', blocksRelease: true, diffFingerprint: 'fp-new-commit' },
      ts: '2026-12-12T00:00:06Z',
    });
    const preHandbackFreshAccepted = Boolean(
      preHandbackTask.reviewResult
      && preHandbackTask.reviewResult.reviewId === 'rev-fresh-25'
      && preHandbackTask.reviewResult.stale === false
      && preHandbackTask.reviewResult.blocksRelease === true
      && (window.__FIRED__.length === firedBeforePreHandback + 1)
    );

    // Codex R4 P2 (frontend): Secondary uncached task MUST NOT compare against another primary task's
    // fallback snapshot (watermark 400) and drop its own valid review seq 300!
    window.SANYUAN_SAMPLE = {
      snapshotAt: '2026-12-12T00:00:10Z',
      task: { id: 'TASK-PRIM0001', taskId: 'TASK-PRIM0001', status: 'ready_to_accept', eventSeq: 400, diffFingerprint: 'fp-prim' },
      agents: [],
    };
    const secTask = {
      id: 'TASK-SEC00002', kind: 'live', liveTaskId: 'TASK-SEC00002', taskRef: 'TASK-SEC00002',
      title: 'Secondary Task', status: 'executing', archived: false, cards: {}, events: [], reviewResult: null,
    };
    const firedBeforeSec = window.__FIRED__.length;
    ingestChatRecord(secTask, {
      id: 'ev-rev-sec-300',
      seq: 300,
      kind: 'review_blocked',
      senderRole: 'codex',
      text: '次级任务真实阻断',
      meta: { reviewId: 'rev-sec-300', reviewSeq: 300, taskRef: 'TASK-SEC00002', mode: 'committee', verdict: 'blocker', blocksRelease: true, diffFingerprint: 'fp-sec' },
      ts: '2026-12-12T00:00:08Z',
    });
    const secondaryUncachedAccepted = Boolean(
      secTask.reviewResult
      && secTask.reviewResult.reviewId === 'rev-sec-300'
      && secTask.reviewResult.stale === false
      && secTask.reviewResult.blocksRelease === true
      && (window.__FIRED__.length === firedBeforeSec + 1)
    );

    // Restore rev-live-1 for the button click test below
    task.reviewResult.reviewId = 'rev-live-1';

    // Codex R1 P2-8: Terminal task disables reviewRunBtn
    const acceptedTask = { ...task, id: 'TASK-DONE0001', liveTaskId: 'TASK-DONE0001', taskRef: 'TASK-DONE0001', status: 'done' };
    const terminalBlocked = isTaskTerminalForReview(acceptedTask);
    const activeAllowed = !isTaskTerminalForReview(task);

    // Codex R1 P1-4: Click rendered rework & override buttons to verify bound reviewId+diffFingerprint
    // and ensure override does NOT fabricate reviewBlockerOverridden when server mergeResult lacks it!
    projects.length = 0;
    projects.push({ id: 'proj-1', name: 'Demo', tasks: [task] });
    activeProjectId = 'proj-1';
    activeTaskId = task.id;
    renderReviewResults();
    function findButtons(root) {
      const out = [];
      if (!root) return out;
      if (root.tagName === 'BUTTON') out.push(root);
      for (const ch of (root.children || [])) out.push(...findButtons(ch));
      return out;
    }
    const btns1 = findButtons(reviewResults);
    const rwBtn = btns1.find((b) => String(b.textContent).includes('转返工'));
    const ovBtn = btns1.find((b) => String(b.textContent).includes('放行合入'));
    if (!rwBtn || !ovBtn) throw new Error('expected rework & override buttons');
    await ovBtn._l.click[0]();
    const ovCall = window.__FETCH_CALLS__.find((c) => c.url.includes('/manage'));
    const snapAfterOv = historicalSnapshots.get('TASK-REV00001');
    const fabricatedOverride = snapAfterOv?.task?.mergeResult?.reviewBlockerOverridden === true;

    // Reset task back to active ready_to_accept to click rework button as well
    task.status = 'running';
    task.confirmedTerminal = '';
    snapAfterOv.task.status = 'ready_to_accept';
    task.reviewResult = {
      reviewId: 'rev-live-2',
      mode: 'committee',
      taskRef: 'TASK-REV00001',
      verdict: 'blocker',
      blocksRelease: true,
      diffFingerprint: 'fp-1',
      stale: false,
      findings: [{ role: 'codex', severity: 'blocker', summary: 'x' }],
      reviewers: [],
    };
    renderReviewResults();
    const rwBtn2 = findButtons(reviewResults).find((b) => String(b.textContent).includes('转返工'));
    await rwBtn2._l.click[0]();
    const rwCall = window.__FETCH_CALLS__.find((c) => c.url.includes('/api/reviews/rework'));

    // B#2: Lifecycle transitions fire notifications ONLY after initialSnapshotSeeded=true
    const beforeLife = window.__FIRED__.length;
    initialSnapshotSeeded = false;
    notifyTaskLifecycleTransition('TASK-LIFE0001', 'Life Demo', { status: 'running' });
    notifyTaskLifecycleTransition('TASK-LIFE0001', 'Life Demo', { status: 'accepted' });
    const preSeedFired = window.__FIRED__.length - beforeLife;
    initialSnapshotSeeded = true;
    notifyTaskLifecycleTransition('TASK-LIFE0002', 'Life Demo 2', { status: 'running' });
    notifyTaskLifecycleTransition('TASK-LIFE0002', 'Life Demo 2', { status: 'ready_to_accept', diffFingerprint: 'fp2' });
    notifyTaskLifecycleTransition('TASK-LIFE0002', 'Life Demo 2', { status: 'accepted' });
    notifyTaskLifecycleTransition('TASK-LIFE0003', 'Life Demo 3', { status: 'running' });
    notifyTaskLifecycleTransition('TASK-LIFE0003', 'Life Demo 3', { status: 'failed' });
    const postSeedFired = window.__FIRED__.length - beforeLife - preSeedFired;

    return {
      fgFired,
      bgFired1,
      bgFired2,
      replayedIngested,
      replayPreservedNull,
      replayFiredCount,
      staleFiredCount,
      staleRetainedHistory,
      staleDidNotClobberFresh,
      olderSameFpSuppressed,
      newerSameFpAccepted,
      knownEmptyFpSuppressed,
      preHandbackFreshAccepted,
      secondaryUncachedAccepted,
      terminalBlocked,
      activeAllowed,
      ovBody: ovCall?.body || null,
      rwBody: rwCall?.body || null,
      fabricatedOverride,
      preSeedFired,
      postSeedFired,
      ingested,
      hasReviewResult: true,
      findingLoc: 'src/app.py:2',
      sseHasCommittee: sseEventKinds.includes('review_committee') && sseEventKinds.includes('review_blocked'),
    };
  };
`;
const ctx = vm.createContext(win);
vm.runInContext(catalogCode, ctx);
vm.runInContext(code.slice(0, idx) + probe + code.slice(idx), ctx);
Promise.resolve(win.__V034_PROBE__()).then((out) => {
  if (out.fgFired !== false) throw new Error('foreground must not fire OS notification');
  if (out.bgFired1 !== true || out.bgFired2 !== false) throw new Error('background notification / dedupe failed: ' + JSON.stringify(out));
  if (!out.replayedIngested || !out.replayPreservedNull || out.replayFiredCount !== 0) throw new Error('replayed event leaked state or notification: ' + JSON.stringify(out));
  if (out.staleFiredCount !== 0 || !out.staleRetainedHistory || !out.staleDidNotClobberFresh) throw new Error('stale live blocker notification/state bug: ' + JSON.stringify(out));
  if (!out.olderSameFpSuppressed || !out.newerSameFpAccepted) throw new Error('same-fp reviewSeq ordering bug: ' + JSON.stringify(out));
  if (!out.knownEmptyFpSuppressed) throw new Error('known empty diffFingerprint after rework leaked stale blocker: ' + JSON.stringify(out));
  if (!out.preHandbackFreshAccepted) throw new Error('pre-handback empty snapshot dropped genuine new live blocker: ' + JSON.stringify(out));
  if (!out.secondaryUncachedAccepted) throw new Error('secondary uncached task polluted by primary task snapshot watermark: ' + JSON.stringify(out));
  if (!out.terminalBlocked || !out.activeAllowed) throw new Error('terminal review button guard failed: ' + JSON.stringify(out));
  if (out.ovBody?.expectedReviewId !== 'rev-live-1' || out.ovBody?.expectedDiffFingerprint !== 'fp-1') throw new Error('override missing bound identity: ' + JSON.stringify(out.ovBody));
  if (out.fabricatedOverride !== false) throw new Error('override fabricated reviewBlockerOverridden client-side');
  if (out.rwBody?.expected_review_id !== 'rev-live-2' || out.rwBody?.expected_diff_fingerprint !== 'fp-1') throw new Error('rework missing bound identity: ' + JSON.stringify(out.rwBody));
  if (out.preSeedFired !== 0 || out.postSeedFired !== 3) throw new Error('lifecycle notifications failed: ' + JSON.stringify(out));
  if (!out.ingested || !out.hasReviewResult || out.findingLoc !== 'src/app.py:2') throw new Error('review ingest failed: ' + JSON.stringify(out));
  if (!out.sseHasCommittee) throw new Error('sseEventKinds missing review_committee / review_blocked');
  console.log('V034_FRONTEND_VM_OK');
}).catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "-e", node_script, str(REPO_ROOT / "window" / "kimi_vendor" / "workbench.js")],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("V034_FRONTEND_VM_OK", proc.stdout)

    def test_v034_version_anchor(self) -> None:
        self.assertEqual(VERSION, "0.9.1")
        self.assertEqual(DEPLOYMENT_ID, "TEAMUP-V091-LOCAL")


if __name__ == "__main__":
    unittest.main()
