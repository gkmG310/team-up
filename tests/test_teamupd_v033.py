"""Comprehensive Murphy's-law tests for Team Up v0.3.3:
- Base-commit cached read-only `.teamup/repo-map.md`
- 7-day Bayesian reliability + normalized quota smart routing
- Stage 2 cross-role read-only technical advisor consult (3-stage repair funnel)
- 6-role live JSONL activity extraction & redaction
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from teamupd import DEPLOYMENT_ID, VERSION
from teamupd.advisor import (
    AdvisorOutcome,
    _cleanup_temp_dir,
    build_advisor_argv,
    build_advisor_brief,
    extract_stack_file_slices,
    format_advisor_plan,
    get_cached_advisor_readiness,
    parse_advisor_verdict,
    run_advisor_consult,
    select_advisor_role,
    verify_advisor_cli_contract,
)
from teamupd.runtime import LocalWorktreeRuntime
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp
from teamupd.store import TeamUpStore
from teamupd.workers import HostCliInfo, WorkerRunOutcome, build_worker_prompt, extract_live_activity, run_worker_cli


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@localhost"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "src").mkdir(exist_ok=True)
    (repo_dir / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo_dir / "tests").mkdir(exist_ok=True)
    (repo_dir / "tests" / "test_app.py").write_text(
        "import os, subprocess, unittest\nfrom src.app import add\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        self.assertEqual(add(1, 2), 3)\n"
        "        self.assertFalse(os.path.exists('.teamup/repo-map.md'))\n"
        "        st = subprocess.run(['git', 'status', '--porcelain'], capture_output=True, text=True, check=True).stdout\n"
        "        self.assertNotIn('.teamup', st)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True).stdout.strip()


class _FakeQuotaBridge:
    def __init__(self, scores: dict[str, float]) -> None:
        self.scores = dict(scores)

    def role_quota_score(self, role: str) -> float:
        return float(self.scores.get(role, 50.0))


class TestV033RepoMapCache(unittest.TestCase):
    def test_cached_readonly_repo_map_never_pollutes_commit_and_prunes_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = _init_git_repo(repo)
            cache_dir = root / "cache"
            rt = LocalWorktreeRuntime(cache_dir=cache_dir)

            wt1 = root / "wt1"
            h1 = rt.prepare_worktree(repo, base, wt1, "teamup/test/c1")
            rm1 = rt.ensure_repo_map_file(h1, ["src/app.py"])
            self.assertIsNotNone(rm1)
            assert rm1 is not None
            self.assertTrue(rm1.is_file())
            self.assertTrue(h1.repo_map_injected)
            content = rm1.read_text(encoding="utf-8")
            self.assertIn("[REPO_MAP]", content)
            self.assertIn("def add", content)
            # Disk cache materialized
            cached_files = list((cache_dir / "repo-maps").glob("*.md"))
            self.assertEqual(len(cached_files), 1)
            # Prompt references file instead of inlining full repo map
            prompt = build_worker_prompt(
                task_ref="TASK-TEST1",
                card_id="c1",
                card_title="demo",
                card_summary="update add",
                workspace=wt1,
                exclusive_paths=["src/app.py"],
                verify_commands=[],
                repo_map_file=rm1,
            )
            self.assertIn(".teamup/repo-map.md", prompt)
            self.assertNotIn("[REPO_MAP]", prompt)

            # Second worktree hits base cache without calling build_repo_map_base_from_paths again
            wt2 = root / "wt2"
            h2 = rt.prepare_worktree(repo, base, wt2, "teamup/test/c2")
            with patch("teamupd.runtime.build_repo_map_base_from_paths", side_effect=AssertionError("cache missed")):
                rm2 = rt.ensure_repo_map_file(h2, ["src/app.py"])
                self.assertIsNotNone(rm2)

            # Commit scoped changes succeeds with NO write_scope_mismatch and removes injected map
            (wt1 / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 0\n", encoding="utf-8")
            diff_res = rt.commit_scoped_changes(h1, ["src/app.py"], "scoped edit")
            self.assertTrue(diff_res.ok, diff_res)
            self.assertEqual(diff_res.changed_paths, ["src/app.py"])
            self.assertFalse((wt1 / ".teamup" / "repo-map.md").exists())

            # Pruning wt2 removes even read-only `.teamup/repo-map.md` cleanly on Windows
            rt.prune_worktree(repo, wt2, "teamup/test/c2")
            self.assertFalse(wt2.exists())

    def test_tracked_user_repo_map_is_never_overwritten_or_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            (repo / ".teamup").mkdir(exist_ok=True)
            (repo / ".teamup" / "repo-map.md").write_text("USER_OWNED_MAP\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "track user map"], cwd=repo, check=True, capture_output=True)
            base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

            rt = LocalWorktreeRuntime(cache_dir=root / "cache")
            wt = root / "wt"
            h = rt.prepare_worktree(repo, base, wt, "teamup/test/user-map")
            self.assertIsNone(rt.ensure_repo_map_file(h, ["src/app.py"]))
            self.assertFalse(h.repo_map_injected)
            self.assertEqual((wt / ".teamup" / "repo-map.md").read_text(encoding="utf-8"), "USER_OWNED_MAP\n")

    def test_tree_oid_cache_ignores_mutable_untracked_files_and_remove_dir_respects_junction_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = _init_git_repo(repo)
            cache_dir = root / "cache"
            rt1 = LocalWorktreeRuntime(cache_dir=cache_dir)

            # Simulate post-checkout hook creating untracked generated/package.json in worktree A only
            wt_a = root / "wt_a"
            h_a = rt1.prepare_worktree(repo, base, wt_a, "teamup/test/hook-a")
            (wt_a / "generated").mkdir()
            (wt_a / "generated" / "package.json").write_text('{"name":"hook"}\n', encoding="utf-8")
            rm_a = rt1.ensure_repo_map_file(h_a, ["src/app.py"])
            self.assertIsNotNone(rm_a)
            assert rm_a is not None
            self.assertNotIn("generated/package.json", rm_a.read_text(encoding="utf-8"))

            # Fresh runtime B sharing disk cache must never see generated/package.json
            rt2 = LocalWorktreeRuntime(cache_dir=cache_dir)
            wt_b = root / "wt_b"
            h_b = rt2.prepare_worktree(repo, base, wt_b, "teamup/test/hook-b")
            rm_b = rt2.ensure_repo_map_file(h_b, ["src/app.py"])
            self.assertIsNotNone(rm_b)
            assert rm_b is not None
            self.assertNotIn("generated/package.json", rm_b.read_text(encoding="utf-8"))

            # P1-6: _remove_dir on Windows must NOT cross NTFS junction boundary to chmod or delete target files
            if os.name == "nt":
                ext_target = root / "external_shared"
                ext_target.mkdir()
                ext_file = ext_target / "locked.txt"
                ext_file.write_text("KEEP_ME\n", encoding="utf-8")
                os.chmod(ext_file, stat.S_IREAD)
                stale_wt = root / "stale_wt"
                stale_wt.mkdir()
                junc = stale_wt / "shared_link"
                proc = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(junc), str(ext_target)], capture_output=True)
                self.assertEqual(proc.returncode, 0)
                try:
                    LocalWorktreeRuntime._remove_dir(stale_wt)
                    self.assertFalse(stale_wt.exists())
                    self.assertTrue(ext_file.is_file())
                    self.assertEqual(ext_file.read_text(encoding="utf-8"), "KEEP_ME\n")
                    # External file read-only attribute must remain intact (chmod never crossed junction)
                    self.assertFalse(bool(ext_file.stat().st_mode & stat.S_IWRITE))
                finally:
                    os.chmod(ext_file, stat.S_IWRITE | stat.S_IREAD)

                # P1-3: _cleanup_injected_repo_map checks .teamup ancestor junction BEFORE leaf, and _cleanup_temp_dir uses no-follow
                ext_teamup = root / "external_teamup"
                ext_teamup.mkdir()
                ext_rm = ext_teamup / "repo-map.md"
                ext_rm.write_text("DO_NOT_TOUCH\n", encoding="utf-8")
                os.chmod(ext_rm, stat.S_IREAD)
                wt_j = root / "wt_j"
                wt_j.mkdir()
                proc_j = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(wt_j / ".teamup"), str(ext_teamup)], capture_output=True)
                self.assertEqual(proc_j.returncode, 0)
                adv_tmp = root / "adv_tmp"
                adv_tmp.mkdir()
                proc_a = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(adv_tmp / "sub"), str(ext_teamup)], capture_output=True)
                self.assertEqual(proc_a.returncode, 0)
                try:
                    self.assertFalse(rt1._cleanup_injected_repo_map(wt_j))
                    _cleanup_temp_dir(adv_tmp)
                    self.assertFalse(adv_tmp.exists())
                    self.assertTrue(ext_rm.is_file())
                    self.assertFalse(bool(ext_rm.stat().st_mode & stat.S_IWRITE))
                finally:
                    os.rmdir(wt_j / ".teamup")
                    os.chmod(ext_rm, stat.S_IWRITE | stat.S_IREAD)

                # P2-3: safe_remove_tree_no_follow MUST NOT chmod shared hardlink (st_nlink > 1)
                hl_orig = root / "hl_orig.txt"
                hl_orig.write_text("HARDLINK_RO\n", encoding="utf-8")
                os.chmod(hl_orig, stat.S_IREAD)
                hl_dir = root / "hl_dir"
                hl_dir.mkdir()
                os.link(hl_orig, hl_dir / "linked.txt")
                try:
                    LocalWorktreeRuntime._remove_dir(hl_dir)
                    self.assertTrue(hl_orig.is_file())
                    self.assertFalse(bool(hl_orig.stat().st_mode & stat.S_IWRITE))
                finally:
                    os.chmod(hl_orig, stat.S_IWRITE | stat.S_IREAD)
                    if (hl_dir / "linked.txt").exists():
                        (hl_dir / "linked.txt").unlink(missing_ok=True)
                    if hl_dir.exists():
                        hl_dir.rmdir()

            # P2-4: Transient unlink failure keeps repo_map_injected=True until confirmed absent
            wt_perm = root / "wt_perm"
            h_perm = rt1.prepare_worktree(repo, base, wt_perm, "teamup/test/perm")
            rm_perm = rt1.ensure_repo_map_file(h_perm, ["src/app.py"])
            self.assertIsNotNone(rm_perm)
            self.assertTrue(h_perm.repo_map_injected)
            orig_unlink = Path.unlink
            failed_once = {"done": False}

            def _flaky_unlink(self_p: Path, *args, **kwargs):
                if self_p.name == "repo-map.md" and not failed_once["done"]:
                    failed_once["done"] = True
                    raise PermissionError("transient lock")
                return orig_unlink(self_p, *args, **kwargs)

            with patch.object(Path, "unlink", _flaky_unlink):
                self.assertFalse(rt1.detach_repo_map(h_perm))
                self.assertTrue(h_perm.repo_map_injected)
                self.assertTrue(rt1.detach_repo_map(h_perm))
                self.assertFalse(h_perm.repo_map_injected)
                self.assertFalse((wt_perm / ".teamup" / "repo-map.md").exists())


class TestV033SmartRouting(unittest.TestCase):
    def test_bayesian_reliability_excludes_infra_and_old_rows_and_guards_exhausted_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TeamUpStore(root / "teamup.sqlite3")
            now = datetime.now(timezone.utc)
            old_ts = (now - timedelta(days=10)).isoformat()
            recent_ts = (now - timedelta(hours=2)).isoformat()

            run_obj = store.create_run(
                project_id="proj-default",
                title="t",
                scope="s",
                lead_role="codex",
                approval_mode="auto",
                base_commit="abc",
                cards=[{"cardId": "c1", "role": "opencode", "title": "c", "summary": "c", "paths": ["src/app.py"]}],
            )
            run_id = run_obj["runId"]
            with closing(sqlite3.connect(str(store.db_path))) as conn:
                rows = [
                    # opencode: 4 passed, 0 failed in window -> (4+2)/(4+3) = 0.8571
                    ("d1", "opencode", "passed", "completed", recent_ts),
                    ("d2", "opencode", "passed", "completed", recent_ts),
                    ("d3", "opencode", "passed", "completed", recent_ts),
                    ("d4", "opencode", "passed", "completed", recent_ts),
                    # Excluded non-host failures for opencode must NOT penalize
                    ("d5", "opencode", "failed", "headless_runner_interrupted", recent_ts),
                    ("d6", "opencode", "failed", "task_cancelled", recent_ts),
                    ("d7", "opencode", "failed", "verify_hook_config_invalid", recent_ts),
                    ("d8", "opencode", "failed", "superseded_landed_3_of_4", recent_ts),
                    # Old failure (>7d) must NOT count
                    ("d9", "opencode", "failed", "headless_timed_out", old_ts),
                    # dsh: 0 passed, 4 failed in window -> (0+2)/(4+3) = 0.2857
                    ("d10", "dsh", "failed", "headless_timed_out", recent_ts),
                    ("d11", "dsh", "failed", "headless_stalled", recent_ts),
                    ("d12", "dsh", "failed", "verify_hook_failed", recent_ts),
                    ("d13", "dsh", "failed", "headless_cli_exit_1", recent_ts),
                ]
                for did, role, st, rc, ts in rows:
                    conn.execute(
                        "INSERT INTO dispatches(dispatch_id, run_id, card_id, attempt, kind, role, status, reason_code, started_at, ended_at) "
                        "VALUES (?, ?, 'c1', 1, 'worker', ?, ?, ?, ?, ?)",
                        (did, run_id, role, st, rc, ts, ts),
                    )
                conn.commit()

            rel = store.role_recent_reliability(window_days=7)
            self.assertEqual(rel["opencode"]["passed"], 4)
            self.assertEqual(rel["opencode"]["failed"], 0)
            self.assertAlmostEqual(rel["opencode"]["score"], 6 / 7, places=3)
            self.assertEqual(rel["dsh"]["passed"], 0)
            self.assertEqual(rel["dsh"]["failed"], 4)
            self.assertAlmostEqual(rel["dsh"]["score"], 2 / 7, places=3)
            self.assertEqual(rel["kimicode"]["total"], 0)
            self.assertAlmostEqual(rel["kimicode"]["score"], 2 / 3, places=3)

            # Equal quota: reliable opencode beats unreliable dsh
            sched = DispatchScheduler(
                store,
                LocalWorktreeRuntime(),
                root / "data",
                quota_bridge=_FakeQuotaBridge({"opencode": 60.0, "dsh": 60.0, "codex": 1.0, "zcode": 0.0, "antigravity": float("nan")}),
                clis={},
            )
            self.assertLess(sched._role_priority("opencode", rel), sched._role_priority("dsh", rel))
            # Exhausted quota (<= 2%) loses even to low-reliability role with healthy quota
            self.assertLess(sched._role_priority("dsh", rel), sched._role_priority("codex", rel))
            # NaN quota must NOT jump to 100% priority (falls back to 50%)
            self.assertLess(sched._role_priority("opencode", rel), sched._role_priority("antigravity", rel))
            # prior_total=0 with prior_passed>1 must remain bounded <= 1.0
            bounded = store.role_recent_reliability(window_days=7, prior_passed=5.0, prior_total=0.0, use_cache=False)
            self.assertLessEqual(bounded["opencode"]["score"], 1.0)

            # P2-3: Generation sync prevents stale pre-commit reader from repopulating cache after finish_dispatch
            store2 = TeamUpStore(root / "race.sqlite3")
            r_race = store2.create_run(
                project_id="proj-default", title="race", scope="s", lead_role="codex",
                approval_mode="auto", base_commit="abc",
                cards=[{"cardId": "cr1", "role": "opencode", "title": "c", "summary": "c", "paths": ["src/app.py"]}],
            )
            claimed = store2.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc1")
            assert claimed is not None
            import threading as _th
            entered_read = _th.Event()
            release_read = _th.Event()
            orig_read = store2._read

            from contextlib import contextmanager as _cm
            @_cm
            def _barrier_read():
                with orig_read() as c:
                    entered_read.set()
                    release_read.wait(timeout=5.0)
                    yield c

            store2._read = _barrier_read  # type: ignore[method-assign]
            t_reader = _th.Thread(target=lambda: store2.role_recent_reliability(window_days=7, use_cache=True))
            t_reader.start()
            self.assertTrue(entered_read.wait(timeout=5.0))
            # While reader holds stale snapshot gen_before, finish_dispatch commits a passed worker
            store2.finish_dispatch(claimed["dispatchId"], passed=True, exit_code=0, commit_sha="1234567")
            release_read.set()
            t_reader.join(timeout=5.0)
            store2._read = orig_read  # type: ignore[method-assign]
            # Subsequent cached read MUST see total=1 (stale reader must not have published total=0)
            after_race = store2.role_recent_reliability(window_days=7, use_cache=True)
            self.assertEqual(after_race["opencode"]["total"], 1)


class TestV033AdvisorAndFunnel(unittest.TestCase):
    def test_advisor_parsing_selection_and_stack_slice_safety(self) -> None:
        clis = {
            "codex": HostCliInfo(role="codex", configured=True, exe="codex.exe", status="ready"),
            "antigravity": HostCliInfo(role="antigravity", configured=True, exe="agy.exe", status="ready"),
            "kimicode": HostCliInfo(role="kimicode", configured=True, exe="kimi.exe", status="cooldown"),
        }
        always_ok = lambda _cli: (True, "ok")
        # Fail-closed when contract is NOT attested (missing/unverified executable)
        self.assertIsNone(select_advisor_role(clis, failing_role="opencode"))
        self.assertFalse(verify_advisor_cli_contract(clis["codex"])[0])
        # Never selects failing role once contract verified
        self.assertEqual(select_advisor_role(clis, failing_role="codex", contract_verifier=always_ok), "antigravity")
        # Skips exhausted quota
        self.assertEqual(
            select_advisor_role(
                clis,
                failing_role="opencode",
                quota_score_fn=lambda r: 2.0 if r == "codex" else 80.0,
                contract_verifier=always_ok,
            ),
            "antigravity",
        )
        # Skips cooldown
        self.assertIsNone(select_advisor_role({"kimicode": clis["kimicode"]}, failing_role="opencode", contract_verifier=always_ok))

        # Strict whole-document JSON schema validation & exclusive_paths enforcement (P2-1: prose quoting JSON rejected!)
        prose_quoting_json = (
            'Here is an illustrative example:\n'
            '```json\n{"verdict":"patch_plan","rootCause":"example","steps":[{"file":"src/app.py","change":"noop"}]}\n```\n'
            'Please check further.'
        )
        self.assertIsNone(parse_advisor_verdict(prose_quoting_json, exclusive_paths=["src/app.py"]))

        good = parse_advisor_verdict(
            '```json\n{"verdict":"patch_plan","rootCause":"wrong return value","steps":[{"file":"src/app.py","change":"return a + b"},{"file":"../escape.py","change":"drop me"},{"file":"src/other.py","change":"out of scope"},{"file":"C:drive.py","change":"drop drive"}],"verifyHint":"run unittest"}\n```',
            exclusive_paths=["src/app.py"],
        )
        self.assertIsNotNone(good)
        assert good is not None
        self.assertEqual(good.verdict, "patch_plan")
        self.assertEqual(good.root_cause, "wrong return value")
        self.assertEqual(len(good.steps), 1)
        self.assertEqual(good.steps[0]["file"], "src/app.py")
        plan = format_advisor_plan(good, advisor_role="codex")
        self.assertIn("[ADVISOR_TECHNICAL_PLAN]", plan)
        self.assertLessEqual(len(plan), 2000)

        # Out-of-scope only steps -> fails closed to None
        self.assertIsNone(
            parse_advisor_verdict(
                '{"verdict":"patch_plan","rootCause":"x","steps":[{"file":"src/other.py","change":"bad"}]}',
                exclusive_paths=["src/app.py"],
            )
        )

        # Malformed / empty steps rejected
        self.assertIsNone(parse_advisor_verdict('{"verdict":"patch_plan","rootCause":"x","steps":[]}'))
        self.assertIsNone(parse_advisor_verdict("not json at all"))
        esc = parse_advisor_verdict('{"verdict":"escalate_execution","rootCause":"rewrite needed","steps":[]}')
        self.assertIsNotNone(esc)
        assert esc is not None
        self.assertEqual(esc.verdict, "escalate_execution")

        # Stack slice extraction rejects traversal, .env/.pem, and redacts secrets + orphan PEM base64
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "wt"
            wt.mkdir()
            (wt / "src").mkdir()
            (wt / "src" / "app.py").write_text("TOKEN = 'sk-proj-1234567890abcdefghijklmnop'\ndef f():\n    return 1\n", encoding="utf-8")
            (wt / ".env").write_text("API_KEY=secret12345\n", encoding="utf-8")
            (Path(tmp) / "outside.py").write_text("SECRET = 1\n", encoding="utf-8")
            trace = (
                'File "../outside.py", line 1\n'
                f'File "{wt / ".env"}", line 1\n'
                f'File "{wt / "src" / "app.py"}", line 2, in f\n'
            )
            slices = extract_stack_file_slices(wt, trace)
            self.assertEqual(len(slices), 1)
            self.assertEqual(slices[0][0], "src/app.py")
            self.assertNotIn("sk-proj-1234567890abcdefghijklmnop", slices[0][1])

        # Contract-verified read-only argv only for codex & antigravity
        codex_argv = build_advisor_argv(clis["codex"], temp_dir=Path("/tmp/adv"), prompt="hello")
        self.assertIn("read-only", codex_argv)
        self.assertIn("--ephemeral", codex_argv)
        agy_argv = build_advisor_argv(clis["antigravity"], temp_dir=Path("/tmp/adv"), prompt="hello")
        self.assertIn("--mode", agy_argv)
        self.assertIn("plan", agy_argv)
        self.assertIn("--sandbox", agy_argv)
        self.assertNotIn("--dangerously-skip-permissions", agy_argv)
        self.assertNotIn("--print-timeout", agy_argv)
        # Non-sandboxed roles rejected
        dsh_cli = HostCliInfo(role="dsh", configured=True, exe="dsh.exe", status="ready")
        self.assertIsNone(select_advisor_role({"dsh": dsh_cli}, failing_role="opencode", contract_verifier=always_ok))
        with self.assertRaises(ValueError):
            build_advisor_argv(dsh_cli, temp_dir=Path("/tmp/adv"), prompt="hello")

        # P1-1 & P2-1: Trusted identity binding + real string version return from observe_cli_contract + zero-probe HTTP status
        with tempfile.TemporaryDirectory() as tmp:
            import hashlib as _hl
            fake_exe = Path(tmp) / ("codex.exe" if os.name == "nt" else "codex")
            fake_exe.write_bytes(b"MZ-fake-codex-binary-bytes")
            good_sha = _hl.sha256(fake_exe.read_bytes()).hexdigest()
            probe_calls = {"n": 0}

            def _fake_observe(role: str, path: Path) -> str:
                probe_calls["n"] += 1
                return "1.2.3"

            # Unpinned binary outside official install root MUST fail BEFORE invoking observe_cli_contract
            unpinned_cli = HostCliInfo(role="codex", configured=True, exe=str(fake_exe), status="ready")
            with patch("teamupd.advisor.verified_cli_version", side_effect=lambda r, ident: _fake_observe(r, ident["path"])):
                ok_unp, reason_unp = verify_advisor_cli_contract(unpinned_cli)
                self.assertFalse(ok_unp)
                self.assertEqual(reason_unp, "advisor_exe_untrusted_location")
                self.assertEqual(probe_calls["n"], 0)

                # Mismatched SHA-256 pin MUST fail BEFORE invoking observe_cli_contract
                bad_pin_cli = HostCliInfo(role="codex", configured=True, exe=str(fake_exe), status="ready", extra={"sha256": "0" * 64})
                ok_bad, reason_bad = verify_advisor_cli_contract(bad_pin_cli)
                self.assertFalse(ok_bad)
                self.assertEqual(reason_bad, "advisor_exe_pin_mismatch")
                self.assertEqual(probe_calls["n"], 0)

                # Valid pinned SHA-256 + real string version "1.2.3" succeeds and caches
                pinned_cli = HostCliInfo(role="codex", configured=True, exe=str(fake_exe), status="ready", extra={"sha256": good_sha})
                # Before warming, non-blocking cached readiness does 0 probes
                self.assertEqual(get_cached_advisor_readiness({"codex": pinned_cli}), [])
                self.assertEqual(probe_calls["n"], 0)
                ok_pin, reason_pin = verify_advisor_cli_contract(pinned_cli)
                self.assertTrue(ok_pin, reason_pin)
                self.assertEqual(probe_calls["n"], 1)
                # Subsequent cached check + status card do 0 extra probes!
                self.assertEqual(get_cached_advisor_readiness({"codex": pinned_cli}), ["codex"])
                st_store = TeamUpStore(Path(tmp) / "s.sqlite3")
                st_rt = LocalWorktreeRuntime()
                st_sched = DispatchScheduler(st_store, st_rt, Path(tmp) / "d", clis={"codex": pinned_cli})
                st_app = TeamUpApp(
                    store=st_store,
                    runtime=st_rt,
                    scheduler=st_sched,
                    quota_bridge=_FakeQuotaBridge({"codex": 80.0}),
                    static_dir=REPO_ROOT / "window" / "kimi_vendor",
                    port=8766,
                    cli_token="tok",
                )
                card1 = st_app.build_status_card()
                card2 = st_app.build_status_card()
                self.assertTrue(card1["capabilities"]["advisorConsult"]["ready"])
                self.assertEqual(card2["capabilities"]["advisorConsult"]["verifiedRoles"], ["codex"])
                self.assertEqual(probe_calls["n"], 1)

            # P2-1: Transient failed probe expires after bounded negative TTL and recovers cleanly
            import teamupd.advisor as _adv_mod
            import trisession.cli_contract as _cc_mod
            flaky_exe = Path(tmp) / ("codex_flaky.exe" if os.name == "nt" else "codex_flaky")
            flaky_exe.write_bytes(b"MZ-flaky-binary-bytes-unique")
            flaky_sha = _hl.sha256(flaky_exe.read_bytes()).hexdigest()
            flaky_cli = HostCliInfo(role="codex", configured=True, exe=str(flaky_exe), status="ready", extra={"sha256": flaky_sha})
            flaky_attempts = {"n": 0}

            def _flaky_observe(role: str, path: Path) -> str:
                flaky_attempts["n"] += 1
                if flaky_attempts["n"] == 1:
                    raise ValueError("cli_incompatible_flags")
                return "2.0.0"

            with patch.object(_cc_mod, "observe_cli_contract", side_effect=_flaky_observe), \
                 patch.object(_adv_mod, "_NEGATIVE_ATTEST_TTL_SEC", 0.0), \
                 patch.object(_cc_mod, "_NEGATIVE_CACHE_TTL_SEC", 0.0):
                ok_f1, _ = verify_advisor_cli_contract(flaky_cli)
                self.assertFalse(ok_f1)
                ok_f2, r_f2 = verify_advisor_cli_contract(flaky_cli)
                self.assertTrue(ok_f2, r_f2)
                self.assertEqual(flaky_attempts["n"], 2)

            # P1-1 (R4): Unpinned binary at official root with invalid handle Authenticode fails closed BEFORE probing --help
            pub_probe_calls = {"n": 0}
            with patch.object(_adv_mod, "_is_trusted_advisor_location", return_value=True), \
                 patch.object(_adv_mod, "_verify_authenticode_handle", return_value=False), \
                 patch.object(_adv_mod, "verified_cli_version", side_effect=lambda *a, **k: pub_probe_calls.__setitem__("n", pub_probe_calls["n"] + 1)):
                ok_pub, reason_pub = verify_advisor_cli_contract(unpinned_cli)
                self.assertFalse(ok_pub)
                self.assertEqual(reason_pub, "advisor_publisher_unverified")
                self.assertEqual(pub_probe_calls["n"], 0)

            # P2-1 (R4): Idle readiness with trigger_refresh=True recovers expired negative entry asynchronously (non-blocking)
            rec_exe = Path(tmp) / ("codex_rec.exe" if os.name == "nt" else "codex_rec")
            rec_exe.write_bytes(b"MZ-recover-binary-bytes-unique")
            rec_sha = _hl.sha256(rec_exe.read_bytes()).hexdigest()
            rec_cli = HostCliInfo(role="codex", configured=True, exe=str(rec_exe), status="ready", extra={"sha256": rec_sha})
            rec_calls = {"n": 0}
            rec_done = __import__("threading").Event()

            def _rec_observe(role: str, path: Path) -> str:
                rec_calls["n"] += 1
                if rec_calls["n"] == 1:
                    raise ValueError("cli_incompatible_flags")
                rec_done.set()
                return "2.1.0"

            with patch.object(_cc_mod, "observe_cli_contract", side_effect=_rec_observe), \
                 patch.object(_adv_mod, "_NEGATIVE_ATTEST_TTL_SEC", 0.0), \
                 patch.object(_adv_mod, "_REFRESH_COOLDOWN_SEC", 0.0), \
                 patch.object(_cc_mod, "_NEGATIVE_CACHE_TTL_SEC", 0.0):
                self.assertFalse(verify_advisor_cli_contract(rec_cli)[0])
                # Non-blocking call triggers background refresh
                _ = get_cached_advisor_readiness({"codex": rec_cli}, trigger_refresh=True)
                self.assertTrue(rec_done.wait(timeout=5.0))
                time.sleep(0.05)
                self.assertEqual(get_cached_advisor_readiness({"codex": rec_cli}, trigger_refresh=False), ["codex"])

            # P2-1 (R5): Background refresh invokes refresh_clis_fn when startup path vanished (e.g. Store upgrade)
            new_exe = Path(tmp) / ("codex_v2.exe" if os.name == "nt" else "codex_v2")
            new_exe.write_bytes(b"MZ-store-upgraded-codex-v2-bytes")
            new_sha = _hl.sha256(new_exe.read_bytes()).hexdigest()
            vanished_cli = HostCliInfo(role="codex", configured=True, exe=str(Path(tmp) / "vanished_v1.exe"), status="ready")
            upgraded_cli = HostCliInfo(role="codex", configured=True, exe=str(new_exe), status="ready", extra={"sha256": new_sha})
            upg_done = __import__("threading").Event()

            def _refresh_upgraded() -> dict[str, HostCliInfo]:
                return {"codex": upgraded_cli}

            def _upg_observe(role: str, path: Path) -> str:
                upg_done.set()
                return "2.3.0"

            with patch.object(_cc_mod, "observe_cli_contract", side_effect=_upg_observe), \
                 patch.object(_adv_mod, "_REFRESH_COOLDOWN_SEC", 0.0):
                _ = get_cached_advisor_readiness({"codex": vanished_cli}, trigger_refresh=True, refresh_clis_fn=_refresh_upgraded)
                self.assertTrue(upg_done.wait(timeout=5.0))
                time.sleep(0.05)
                self.assertEqual(get_cached_advisor_readiness({"codex": upgraded_cli}, trigger_refresh=False), ["codex"])

            # P2-1 (R6): Bounded periodic discovery runs even when BOTH current cached roles are healthy and old exe still exists
            v3_exe = Path(tmp) / ("codex_v3.exe" if os.name == "nt" else "codex_v3")
            v3_exe.write_bytes(b"MZ-store-side-by-side-upgraded-codex-v3")
            v3_sha = _hl.sha256(v3_exe.read_bytes()).hexdigest()
            v3_cli = HostCliInfo(role="codex", configured=True, exe=str(v3_exe), status="ready", extra={"sha256": v3_sha})
            agy_exe = Path(tmp) / ("agy_ok.exe" if os.name == "nt" else "agy_ok")
            agy_exe.write_bytes(b"MZ-healthy-agy-binary-bytes")
            agy_sha = _hl.sha256(agy_exe.read_bytes()).hexdigest()
            agy_cli = HostCliInfo(role="antigravity", configured=True, exe=str(agy_exe), status="ready", extra={"sha256": agy_sha})
            with patch.object(_cc_mod, "observe_cli_contract", return_value="2.4.0"):
                self.assertTrue(verify_advisor_cli_contract(agy_cli)[0])
            sbs_calls = {"n": 0}
            sbs_done = __import__("threading").Event()

            def _refresh_side_by_side() -> dict[str, HostCliInfo]:
                sbs_calls["n"] += 1
                return {"codex": v3_cli, "antigravity": agy_cli}

            def _sbs_observe(role: str, path: Path) -> str:
                if Path(path).name == v3_exe.name:
                    sbs_done.set()
                return "2.5.0"

            both_healthy = {"codex": upgraded_cli, "antigravity": agy_cli}
            with patch.object(_cc_mod, "observe_cli_contract", side_effect=_sbs_observe), \
                 patch.object(_adv_mod, "_REFRESH_COOLDOWN_SEC", 0.0), \
                 patch.object(_adv_mod, "_PERIODIC_DISCOVERY_TTL_SEC", 0.0):
                scheduled = _adv_mod.schedule_advisor_refresh_if_needed(both_healthy, refresh_clis_fn=_refresh_side_by_side)
                self.assertTrue(scheduled)
                self.assertTrue(sbs_done.wait(timeout=5.0))
                time.sleep(0.05)
                self.assertEqual(sbs_calls["n"], 1)
                self.assertEqual(get_cached_advisor_readiness({"codex": v3_cli, "antigravity": agy_cli}, trigger_refresh=False), ["codex", "antigravity"])
            # Immediately afterwards under normal 60s periodic TTL, healthy entries do NOT re-schedule discovery
            with patch.object(_adv_mod, "_REFRESH_COOLDOWN_SEC", 0.0), \
                 patch.object(_adv_mod, "_PERIODIC_DISCOVERY_TTL_SEC", 60.0):
                self.assertFalse(_adv_mod.schedule_advisor_refresh_if_needed({"codex": v3_cli, "antigravity": agy_cli}, refresh_clis_fn=_refresh_side_by_side))

            # P2-3 (R5) & P1 (R5 & R6): _hold_verified_advisor_exe propagates caller OSError cleanly, fails closed on unguarded mutable ancestor,
            # and refuses spoofed process ProgramFiles\WindowsApps even on WinError 5
            with self.assertRaisesRegex(OSError, "caller_boom"):
                with _adv_mod._hold_verified_advisor_exe(upgraded_cli) as (held, reason):
                    self.assertIsNotNone(held, reason)
                    raise OSError("caller_boom")
            # Handle must have been closed in finally: opening for write succeeds now
            with open(new_exe, "r+b"):
                pass

            if os.name == "nt":
                real_api = _adv_mod._win32_handle_api()
                fake_api = type("FakeApi", (), {
                    "create_file": staticmethod(lambda *a, **k: __import__("ctypes").c_void_p(-1).value),
                    "close_handle": real_api.close_handle,
                })()
                with patch.object(_adv_mod, "_win32_handle_api", return_value=fake_api):
                    with _adv_mod._hold_verified_advisor_exe(upgraded_cli) as (held_fail, reason_fail):
                        self.assertIsNone(held_fail)
                        self.assertEqual(reason_fail, "advisor_ancestor_guard_failed")

                # R6 P1: Spoofing os.environ['ProgramFiles'] to a temp WindowsApps directory must NEVER satisfy the exception
                spoof_root = Path(tmp) / "FakeProgramFiles"
                spoof_wa = spoof_root / "WindowsApps"
                spoof_pkg = spoof_wa / "OpenAI.Codex_1.0.0.0_x64__fake"
                spoof_exe = spoof_pkg / "app" / "resources" / "codex.exe"
                spoof_exe.parent.mkdir(parents=True, exist_ok=True)
                spoof_exe.write_bytes(b"MZ-spoofed-windowsapps-codex")
                spoof_sha = _hl.sha256(spoof_exe.read_bytes()).hexdigest()
                spoof_unpinned = HostCliInfo(role="codex", configured=True, exe=str(spoof_exe), status="ready")
                spoof_pinned = HostCliInfo(role="codex", configured=True, exe=str(spoof_exe), status="ready", extra={"sha256": spoof_sha})
                with patch.dict(os.environ, {"ProgramFiles": str(spoof_root)}):
                    # Unpinned location check uses SHGetKnownFolderPath, NOT os.environ['ProgramFiles']
                    self.assertFalse(_adv_mod._is_trusted_advisor_location("codex", spoof_exe))
                    self.assertEqual(verify_advisor_cli_contract(spoof_unpinned), (False, "advisor_exe_untrusted_location"))
                    # Even if pinned and WindowsApps open fails with WinError 5, OS identity/protection proof MUST reject it
                    spoof_wa_norm = os.path.normcase(str(spoof_wa.resolve()))
                    spoof_hit = {"n": 0}
                    def _spoof_create_file(path_str, *args):
                        if os.path.normcase(str(Path(path_str).resolve())) == spoof_wa_norm:
                            spoof_hit["n"] += 1
                            __import__("ctypes").set_last_error(5)
                            return __import__("ctypes").c_void_p(-1).value
                        return real_api.create_file(path_str, *args)
                    spoof_api = type("SpoofApi", (), {
                        "create_file": staticmethod(_spoof_create_file),
                        "close_handle": real_api.close_handle,
                        "read_file": real_api.read_file,
                        "set_fp": real_api.set_fp,
                        "get_final_path": real_api.get_final_path,
                        "local_free": real_api.local_free,
                        "get_pkg_path": real_api.get_pkg_path,
                        "get_security_info": real_api.get_security_info,
                        "sid_to_str": real_api.sid_to_str,
                        "sh_get_known_folder": real_api.sh_get_known_folder,
                        "co_task_mem_free": real_api.co_task_mem_free,
                    })()
                    with patch.object(_adv_mod, "_win32_handle_api", return_value=spoof_api):
                        with _adv_mod._hold_verified_advisor_exe(spoof_pinned) as (held_sp, reason_sp):
                            self.assertEqual(spoof_hit["n"], 1)
                            self.assertIsNone(held_sp)
                            self.assertEqual(reason_sp, "advisor_ancestor_guard_failed")

        # P1-1 (R4), P1-3, P2-2 (R4 & R5): build_advisor_brief excludes tracked .env, redacts tracked/untracked multiline creds,
        # omits ambiguous redaction boundaries, reserves untracked budget, and emits explicit marker for >256 KiB edits
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            (repo / ".env").write_text("SAMPLE_ENV_FLAG=initial\n", encoding="utf-8")
            (repo / "src" / "tracked_cfg.yaml").write_text("service: demo\napi_key: |\n  tracked_yaml_old_111\n", encoding="utf-8")
            (repo / "src" / "tracked_creds.py").write_text('NAME = "ok"\nSECRET_KEY = """\ntracked_py_old_222\n"""\n', encoding="utf-8")
            (repo / "src" / "huge.py").write_text(("x = 1\n" * 45000) + "TAIL = 'old'\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add benign env and tracked multiline fixtures"], cwd=repo, check=True, capture_output=True)
            base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
            rt = LocalWorktreeRuntime(cache_dir=root / "cache")
            h = rt.prepare_worktree(repo, base, root / "wt", "teamup/test/env-diff")
            (h.worktree_dir / ".env").write_text("SAMPLE_ENV_FLAG=changed_value_should_not_appear\n", encoding="utf-8")
            (h.worktree_dir / "src" / "tracked_cfg.yaml").write_text("service: demo2\napi_key: |\n  tracked_yaml_new_333\n", encoding="utf-8")
            (h.worktree_dir / "src" / "tracked_creds.py").write_text('NAME = "ok2"\nSECRET_KEY = """\ntracked_py_new_444\n"""\n', encoding="utf-8")
            (h.worktree_dir / "src" / "huge.py").write_text(("x = 1\n" * 45000) + "TAIL = 'new'\n", encoding="utf-8")
            # Long tracked edit (>14,000 chars) must NOT squeeze out approved untracked new files
            long_lines = "\n".join(f"x_{i} = {i}  # padding line for tracked diff budget test" for i in range(320))
            (h.worktree_dir / "src" / "app.py").write_text(f"def add(a: int, b: int) -> int:\n    return a - b\n{long_lines}\n", encoding="utf-8")
            (h.worktree_dir / "src" / "new_mod.py").write_text(
                'NEW_MOD_SENTINEL = 42\nSECRET_KEY = """\nmultiline_py_secret_67890\n"""\n',
                encoding="utf-8",
            )
            (h.worktree_dir / "src" / "cfg.yaml").write_text(
                "service: demo\napi_key: |\n  multiline_yaml_secret_12345\n",
                encoding="utf-8",
            )
            (h.worktree_dir / "src" / "ambig.py").write_text(
                'SECRET_KEY = """\nunclosed_ambiguous_secret_55555\n',
                encoding="utf-8",
            )
            (h.worktree_dir / "src" / "out_of_scope.py").write_text("OUT_OF_SCOPE_SENTINEL = 99\n", encoding="utf-8")
            brief = build_advisor_brief(
                job={
                    "taskRef": "TASK-1", "cardId": "c1", "cardTitle": "t", "cardSummary": "s", "role": "opencode",
                    "paths": ["src/app.py", "src/tracked_cfg.yaml", "src/tracked_creds.py", "src/huge.py", "src/new_mod.py", "src/cfg.yaml", "src/ambig.py", ".env"],
                },
                handle=h,
                verify_failure={"checkName": "test", "exitCode": 1, "outputPreview": f'File "{h.worktree_dir / "src" / "app.py"}", line 2'},
            )
            for leaked in (
                "changed_value_should_not_appear",
                "tracked_yaml_old_111", "tracked_yaml_new_333",
                "tracked_py_old_222", "tracked_py_new_444",
                "multiline_py_secret_67890", "multiline_yaml_secret_12345",
                "unclosed_ambiguous_secret_55555",
                "OUT_OF_SCOPE_SENTINEL",
            ):
                self.assertNotIn(leaked, brief, f"leaked {leaked}")
            self.assertIn("src/app.py", brief)
            self.assertIn("NEW_MOD_SENTINEL", brief)
            self.assertIn("ambiguous redaction boundary", brief)
            self.assertIn("exceeds 256 KiB inspection limit", brief)
            self.assertNotIn(str(h.worktree_dir), brief)

            # P2-2 (R6): 15 ordinary tracked edits + 1 >256 KiB tail-edited tracked file + 1 untracked file MUST preserve
            # the oversized filename & omission marker AND untracked file inside the 12,000-char diff budget
            repo16 = root / "repo16"
            _init_git_repo(repo16)
            for idx in range(15):
                (repo16 / "src" / f"mod_{idx:02d}.py").write_text(
                    "\n".join(f"VAL_{idx}_{j} = {j}  # baseline line for budget stress test" for j in range(30)) + "\n",
                    encoding="utf-8",
                )
            (repo16 / "src" / "zz_tail_huge.py").write_text(("y = 1\n" * 45000) + "TAIL_MARK = 'old'\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo16, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add 15 ordinary + 1 huge tracked"], cwd=repo16, check=True, capture_output=True)
            base16 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo16, check=True, capture_output=True, text=True).stdout.strip()
            h16 = rt.prepare_worktree(repo16, base16, root / "wt16", "teamup/test/budget16")
            for idx in range(15):
                (h16.worktree_dir / "src" / f"mod_{idx:02d}.py").write_text(
                    "\n".join(f"VAL_{idx}_{j} = {j + 100}  # edited line for budget stress test" for j in range(30)) + "\n",
                    encoding="utf-8",
                )
            (h16.worktree_dir / "src" / "zz_tail_huge.py").write_text(("y = 1\n" * 45000) + "TAIL_MARK = 'new'\n", encoding="utf-8")
            (h16.worktree_dir / "src" / "new_untracked.py").write_text("UNTRACKED_16_SENTINEL = True\n", encoding="utf-8")
            diff16 = _adv_mod._collect_worktree_diff_for_advisor(h16, max_chars=12_000, exclusive_paths=None)
            self.assertLessEqual(len(diff16), 12_000)
            self.assertIn("src/zz_tail_huge.py", diff16)
            self.assertIn("exceeds 256 KiB inspection limit", diff16)
            self.assertIn("UNTRACKED_16_SENTINEL", diff16)

            # Also verify files past _MAX_TRACKED_FILES (16) are explicitly listed in the compact omitted-files footer
            for idx in range(15, 19):
                (repo16 / "src" / f"mod_{idx:02d}.py").write_text("Z = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo16, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add extra tracked files"], cwd=repo16, check=True, capture_output=True)
            base20 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo16, check=True, capture_output=True, text=True).stdout.strip()
            h20 = rt.prepare_worktree(repo16, base20, root / "wt20", "teamup/test/budget20")
            for idx in range(19):
                (h20.worktree_dir / "src" / f"mod_{idx:02d}.py").write_text(f"EDITED_{idx} = 2\n", encoding="utf-8")
            (h20.worktree_dir / "src" / "zz_tail_huge.py").write_text(("y = 1\n" * 45000) + "TAIL_MARK = 'new2'\n", encoding="utf-8")
            diff20 = _adv_mod._collect_worktree_diff_for_advisor(h20, max_chars=12_000, exclusive_paths=None)
            self.assertLessEqual(len(diff20), 12_000)
            self.assertIn("src/zz_tail_huge.py", diff20)
            self.assertIn("omitted tracked changed files", diff20)

            # P2-2 (R7): 16 oversized untracked files under ~140-char paths fit complete marker lines and report dropped count in footer
            repo_m = root / "repo_markers"
            _init_git_repo(repo_m)
            base_m = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_m, check=True, capture_output=True, text=True).stdout.strip()
            hm = rt.prepare_worktree(repo_m, base_m, root / "wt_markers", "teamup/test/markers16")
            (hm.worktree_dir / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 1\n", encoding="utf-8")
            deep_prefix = "src/very_long_segment_alpha_001/very_long_segment_beta_002/very_long_segment_gamma_003/very_long_segment_delta_004"
            deep_dir = hm.worktree_dir / deep_prefix
            deep_dir.mkdir(parents=True, exist_ok=True)
            big_payload = b"A" * (270 * 1024)
            for idx in range(16):
                (deep_dir / f"oversized_generated_artifact_{idx:02d}.py").write_bytes(big_payload)
            (hm.worktree_dir / "src" / "small_new.py").write_text("SMALL_NEW_OK = 1\n", encoding="utf-8")
            diff_m = _adv_mod._collect_worktree_diff_for_advisor(hm, max_chars=12_000, exclusive_paths=None)
            self.assertLessEqual(len(diff_m), 12_000)
            marker_lines = [ln for ln in diff_m.splitlines() if ln.startswith("# [omitted untracked]: ")]
            self.assertGreater(len(marker_lines), 0)
            for ln in marker_lines:
                self.assertTrue(ln.endswith("(exceeds 256 KiB inspection limit)"), f"truncated marker line: {ln}")
            import re as _re
            m_footer = _re.search(r"# \[omitted untracked changed files \((\d+)\) — inspect locally\]:", diff_m)
            if len(marker_lines) < 16:
                self.assertIsNotNone(m_footer, f"missing overflow footer in:\n{diff_m}")
                assert m_footer is not None
                self.assertEqual(len(marker_lines) + int(m_footer.group(1)), 16)
            else:
                self.assertEqual(len(marker_lines), 16)
            # Also stress tighter 6,000-char budget with zero ordinary untracked previews so marker overflow MUST trigger
            (hm.worktree_dir / "src" / "small_new.py").unlink()
            diff_m_tight = _adv_mod._collect_worktree_diff_for_advisor(hm, max_chars=6_000, exclusive_paths=None)
            self.assertLessEqual(len(diff_m_tight), 6_000)
            tight_lines = [ln for ln in diff_m_tight.splitlines() if ln.startswith("# [omitted untracked]: ")]
            self.assertGreater(len(tight_lines), 0)
            self.assertLess(len(tight_lines), 16)
            for ln in tight_lines:
                self.assertTrue(ln.endswith("(exceeds 256 KiB inspection limit)"), f"truncated tight marker line: {ln}")
            m_tight_footer = _re.search(r"# \[omitted untracked changed files \((\d+)\) — inspect locally\]:", diff_m_tight)
            self.assertIsNotNone(m_tight_footer, f"missing tight overflow footer in:\n{diff_m_tight}")
            assert m_tight_footer is not None
            self.assertEqual(len(tight_lines) + int(m_tight_footer.group(1)), 16)

            # P2 (R8): Long (~190-char) tracked oversized path preserves complete omission reason (never chopped to '# [...'),
            # ultra-long path falls back to compact marker capping path independently of reason, and ultra-tight budget counts in footer
            repo_lt = root / "lt"
            _init_git_repo(repo_lt)
            long_rel = (
                "src/nested_module_segment_001/nested_module_segment_002/nested_module_segment_003/"
                "nested_module_segment_004/nested_module_segment_005/nested_module_segment_006/tail_oversized_target_file_9.py"
            )
            self.assertGreaterEqual(len(long_rel), 190)
            long_file = repo_lt / long_rel
            long_file.parent.mkdir(parents=True, exist_ok=True)
            long_file.write_text(("z = 1\n" * 45000) + "TAIL = 'v1'\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo_lt, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add 190-char oversized tracked file"], cwd=repo_lt, check=True, capture_output=True)
            base_lt = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_lt, check=True, capture_output=True, text=True).stdout.strip()
            hlt = rt.prepare_worktree(repo_lt, base_lt, root / "wl", "teamup/test/longtracked")
            (hlt.worktree_dir / long_rel).write_text(("z = 1\n" * 45000) + "TAIL = 'v2'\n", encoding="utf-8")
            diff_lt = _adv_mod._collect_worktree_diff_for_advisor(hlt, max_chars=12_000, exclusive_paths=[long_rel])
            self.assertLessEqual(len(diff_lt), 12_000)
            self.assertIn(long_rel, diff_lt)
            self.assertIn("exceeds 256 KiB inspection limit", diff_lt)
            self.assertNotIn("# [...", diff_lt)

            # Very long (~350-char) synthetic marker falls back to compact complete marker with path capped independently of reason
            very_long_rel = "src/" + "/".join(f"very_deep_package_dir_{i:02d}" for i in range(14)) + "/huge_target.py"
            self.assertGreater(len(very_long_rel), 330)
            very_long_marker = f"--- a/{very_long_rel}\n+++ b/{very_long_rel}\n# [omitted: file exceeds 256 KiB inspection limit; inspect locally]"
            assembled_vl = _adv_mod._assemble_budgeted_diff_section(
                [], [(very_long_rel, very_long_marker)], [], 12_000, scrub_roots=(), section_kind="tracked"
            )
            self.assertTrue(assembled_vl.endswith("(exceeds 256 KiB inspection limit)"), f"unexpected compact marker: {assembled_vl}")
            self.assertIn("huge_target.py", assembled_vl)
            self.assertLessEqual(len(assembled_vl), 240)

            # Tight budget (95 chars) still fits complete compact marker with path capped independently of reason
            assembled_95 = _adv_mod._assemble_budgeted_diff_section(
                [], [(very_long_rel, very_long_marker)], [], 95, scrub_roots=(), section_kind="tracked"
            )
            self.assertLessEqual(len(assembled_95), 95)
            self.assertTrue(assembled_95.endswith("(exceeds 256 KiB inspection limit)"), assembled_95)

            # Ultra-tight budget (67 chars) where even a compact marker cannot fit MUST count the marker in the footer
            assembled_tiny = _adv_mod._assemble_budgeted_diff_section(
                [], [(very_long_rel, very_long_marker)], [], 67, scrub_roots=(), section_kind="tracked"
            )
            self.assertLessEqual(len(assembled_tiny), 67)
            self.assertIn("# [omitted tracked changed files (1) — inspect locally]:", assembled_tiny)

            # P2-1 (R7): Numeric package version sorting selects 26.1001.5006.0 over 26.930.5006.0 in BOTH HKCU and glob branches,
            # and real DispatchScheduler.refresh_clis updates sched.clis via periodic background discovery
            import teamupd.workers as _wrk_mod
            fake_wa = root / "FakePF" / "WindowsApps"
            pkg_old_name = "OpenAI.Codex_26.930.5006.0_x64__2p2nqsd0c76g0"
            pkg_new_name = "OpenAI.Codex_26.1001.5006.0_x64__2p2nqsd0c76g0"
            old_pkg_dir = fake_wa / pkg_old_name
            new_pkg_dir = fake_wa / pkg_new_name
            old_codex = old_pkg_dir / "app" / "resources" / "codex.exe"
            new_codex = new_pkg_dir / "app" / "resources" / "codex.exe"
            old_codex.parent.mkdir(parents=True, exist_ok=True)
            new_codex.parent.mkdir(parents=True, exist_ok=True)
            old_codex.write_bytes(b"MZ-codex-26.930.5006.0")
            new_codex.write_bytes(b"MZ-codex-26.1001.5006.0")

            if os.name == "nt":
                import winreg as _winreg
                reg_pkgs = {
                    pkg_old_name: str(old_pkg_dir),
                    pkg_new_name: str(new_pkg_dir),
                }
                pkg_keys = list(reg_pkgs.keys())

                class _FakeRegKey:
                    def __init__(self, sub_name: str | None = None):
                        self.sub_name = sub_name
                    def __enter__(self):
                        return self
                    def __exit__(self, *a):
                        return False

                def _fake_open_key(root_or_key, sub_path):
                    if isinstance(root_or_key, _FakeRegKey):
                        if sub_path in reg_pkgs:
                            return _FakeRegKey(sub_path)
                        raise OSError("missing subkey")
                    return _FakeRegKey(None)

                def _fake_enum_key(k, idx):
                    if idx < len(pkg_keys):
                        return pkg_keys[idx]
                    raise OSError("no more items")

                def _fake_query_value(k, name):
                    if name == "PackageRootFolder" and k.sub_name in reg_pkgs:
                        return (reg_pkgs[k.sub_name], _winreg.REG_SZ)
                    raise OSError("missing value")

                with patch.object(_winreg, "OpenKey", side_effect=_fake_open_key), \
                     patch.object(_winreg, "EnumKey", side_effect=_fake_enum_key), \
                     patch.object(_winreg, "QueryValueEx", side_effect=_fake_query_value):
                    # Direct HKCU branch picks 26.1001.5006.0 over 26.930.5006.0
                    self.assertEqual(Path(_wrk_mod._discover_codex_exe()).resolve(), new_codex.resolve())

                    # Exercise through real DispatchScheduler.refresh_clis + periodic background refresh
                    r7_store = TeamUpStore(root / "r7_disc.sqlite3")
                    r7_sched = DispatchScheduler(r7_store, rt, root / "r7_data", clis=None)
                    old_sha = _hl.sha256(old_codex.read_bytes()).hexdigest()
                    r7_sched._clis["codex"] = HostCliInfo(role="codex", configured=True, exe=str(old_codex), status="ready", extra={"sha256": old_sha})
                    r7_done = __import__("threading").Event()
                    orig_refresh = r7_sched.refresh_clis

                    def _spy_refresh():
                        res = orig_refresh()
                        r7_done.set()
                        return res

                    with patch.object(_adv_mod, "_REFRESH_COOLDOWN_SEC", 0.0), \
                         patch.object(_adv_mod, "_PERIODIC_DISCOVERY_TTL_SEC", 0.0), \
                         patch.object(_adv_mod, "warm_advisor_contracts", return_value={}):
                        self.assertTrue(_adv_mod.schedule_advisor_refresh_if_needed(r7_sched.clis(), refresh_clis_fn=_spy_refresh))
                        self.assertTrue(r7_done.wait(timeout=5.0))
                        time.sleep(0.05)
                    self.assertEqual(Path(r7_sched.clis()["codex"].exe).resolve(), new_codex.resolve())

                # Glob fallback branch (when HKCU OpenKey fails) ALSO picks 26.1001.5006.0 over 26.930.5006.0
                with patch.object(_winreg, "OpenKey", side_effect=OSError("no reg")), \
                     patch.dict(os.environ, {"ProgramFiles": str(root / "FakePF")}):
                    self.assertEqual(Path(_wrk_mod._discover_codex_exe()).resolve(), new_codex.resolve())

            # P1-2 (R4): On Windows, run_advisor_consult holds FILE_SHARE_READ handle pinned open across subprocess creation
            if os.name == "nt":
                pin_exe = root / "pinned_codex.exe"
                pin_exe.write_bytes(b"MZ-handle-pinned-codex-bytes")
                pin_sha = _hl.sha256(pin_exe.read_bytes()).hexdigest()
                pin_cli = HostCliInfo(role="codex", configured=True, exe=str(pin_exe), status="ready", extra={"sha256": pin_sha})
                write_blocked = {"blocked": False}

                def _mock_headless_check_lock(argv, cwd, **kw):
                    try:
                        with open(pin_exe, "r+b"):
                            write_blocked["blocked"] = False
                    except PermissionError:
                        write_blocked["blocked"] = True
                    from types import SimpleNamespace
                    return SimpleNamespace(
                        status="exited", exit_code=0,
                        stdout=b'{"type":"item.completed","item":{"type":"agent_message","text":"{\\"verdict\\":\\"escalate_execution\\",\\"rootCause\\":\\"x\\",\\"steps\\":[]}"}}\n{"type":"turn.completed"}\n',
                        stderr=b"",
                    )

                with patch.object(_cc_mod, "observe_cli_contract", return_value="2.2.0"), \
                     patch("teamupd.advisor.run_headless_process", side_effect=_mock_headless_check_lock):
                    out_adv = run_advisor_consult(
                        pin_cli,
                        job={"taskRef": "TASK-1", "cardId": "c1", "cardTitle": "t", "cardSummary": "s", "role": "opencode", "paths": ["src/app.py"]},
                        handle=h,
                        verify_failure={"checkName": "test", "exitCode": 1, "outputPreview": "err"},
                    )
                    self.assertTrue(out_adv.ok, out_adv)
                    self.assertTrue(write_blocked["blocked"], "FILE_SHARE_READ handle must block concurrent writes during launch!")

    def test_three_stage_funnel_skips_advisor_when_stage1_passes_and_rescues_when_stage1_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = _init_git_repo(repo)
            store = TeamUpStore(root / "teamup.sqlite3")
            proj = store.create_project(name="p", workspace_path=str(repo))
            rt = LocalWorktreeRuntime(cache_dir=root / "cache")

            clis = {
                "opencode": HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready"),
                "codex": HostCliInfo(role="codex", configured=True, exe="codex.exe", status="ready"),
            }

            # Case 1: Turn 0 fails verify -> Stage 1 (Turn 1) self-fixes -> Advisor MUST NOT be called
            advisor_calls: list[str] = []
            turn_seen = {"n": 0}

            def _worker_stage1_passes(cli, *, workspace, prompt, **kwargs):
                turn_seen["n"] += 1
                if turn_seen["n"] == 1:
                    (workspace / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
                else:
                    (workspace / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 0\n", encoding="utf-8")
                return WorkerRunOutcome(completed=True, exit_code=0, session_id="sid-1", summary="updated")

            def _advisor_should_not_run(*args, **kwargs):
                advisor_calls.append("called")
                return AdvisorOutcome(ok=True, advisor_role="codex", verdict="patch_plan", reason_code="advisor_patch_plan", plan_text="plan")

            proj_id = proj.get("projectId") or proj.get("id")
            run1 = store.create_run(
                project_id=proj_id,
                title="stage1-ok",
                scope="s",
                lead_role="codex",
                approval_mode="auto",
                base_commit=base,
                cards=[{
                    "cardId": "c1", "role": "opencode", "title": "fix add", "summary": "keep add",
                    "paths": ["src/app.py"],
                    "verifyCommands": ["python -m unittest tests/test_app.py"],
                }],
            )
            sched1 = DispatchScheduler(
                store, rt, root / "d1",
                quota_bridge=_FakeQuotaBridge({"opencode": 80.0, "codex": 80.0}),
                clis=clis,
                worker_runner=_worker_stage1_passes,
                advisor_runner=_advisor_should_not_run,
                advisor_contract_verifier=lambda _c: (True, "ok"),
            )
            sched1.start()
            try:
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline:
                    d = store.get_run_detail(run1["taskRef"])
                    if d["status"] in ("ready_to_accept", "failed"):
                        break
                    time.sleep(0.1)
                d = store.get_run_detail(run1["taskRef"])
                self.assertEqual(d["status"], "ready_to_accept")
                self.assertEqual(advisor_calls, [])
            finally:
                sched1.stop()
            store.cancel_run(run1["taskRef"])

            # Case 2: Turn 0 fails -> Turn 1 still fails -> Stage 2 advisor gives patch_plan -> Turn 2 passes!
            advisor_prompts: list[str] = []
            turn2_seen = {"n": 0}

            def _worker_needs_advisor(cli, *, workspace, prompt, **kwargs):
                turn2_seen["n"] += 1
                if turn2_seen["n"] <= 2:
                    (workspace / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
                else:
                    advisor_prompts.append(prompt)
                    (workspace / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 0\n", encoding="utf-8")
                return WorkerRunOutcome(completed=True, exit_code=0, session_id="sid-2", summary="done")

            def _advisor_gives_plan(cli, *, job, handle, verify_failure, **kwargs):
                advisor_calls.append(cli.role)
                return AdvisorOutcome(
                    ok=True,
                    advisor_role=cli.role,
                    verdict="patch_plan",
                    reason_code="advisor_patch_plan",
                    duration_sec=1.2,
                    root_cause="subtracted instead of added",
                    plan_text="[ADVISOR_TECHNICAL_PLAN]\n1. src/app.py: change a - b to a + b",
                )

            run2 = store.create_run(
                project_id=proj_id,
                title="stage2-rescue",
                scope="s",
                lead_role="codex",
                approval_mode="auto",
                base_commit=base,
                cards=[{
                    "cardId": "c2", "role": "opencode", "title": "fix add", "summary": "keep add",
                    "paths": ["src/app.py"],
                    "verifyCommands": ["python -m unittest tests/test_app.py"],
                }],
            )
            sched2 = DispatchScheduler(
                store, rt, root / "d2",
                quota_bridge=_FakeQuotaBridge({"opencode": 80.0, "codex": 80.0}),
                clis=clis,
                worker_runner=_worker_needs_advisor,
                advisor_runner=_advisor_gives_plan,
                advisor_contract_verifier=lambda _c: (True, "ok"),
            )
            sched2.start()
            try:
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline:
                    d = store.get_run_detail(run2["taskRef"])
                    if d["status"] in ("ready_to_accept", "failed"):
                        break
                    time.sleep(0.1)
                d = store.get_run_detail(run2["taskRef"])
                self.assertEqual(d["status"], "ready_to_accept")
                self.assertEqual(advisor_calls, ["codex"])
                self.assertEqual(len(advisor_prompts), 1)
                self.assertIn("[ADVISOR_TECHNICAL_PLAN]", advisor_prompts[0])
                card = d["cards"][0]
                self.assertTrue(card["delivery"]["advisorConsult"]["rescued"])
                # Telemetry event recorded
                with closing(sqlite3.connect(str(store.db_path))) as conn:
                    cnt = conn.execute(
                        "SELECT COUNT(*) FROM telemetry_events WHERE category='advisor' AND event_name='advisor_consult'"
                    ).fetchone()[0]
                self.assertEqual(cnt, 1)
            finally:
                sched2.stop()
            store.cancel_run(run2["taskRef"])

            # Case 3: Advisor returns escalate_execution -> skips Turn 2, caps at 1 consult, hands off to Stage 3 Attempt 2
            esc_advisor_calls: list[str] = []
            attempt_roles: list[str] = []

            def _worker_esc(cli, *, workspace, prompt, **kwargs):
                attempt_roles.append(cli.role)
                if cli.role == "opencode":
                    (workspace / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
                else:
                    (workspace / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 0\n", encoding="utf-8")
                return WorkerRunOutcome(completed=True, exit_code=0, session_id=f"sid-{cli.role}", summary="done")

            def _advisor_escalates(cli, *, job, handle, verify_failure, **kwargs):
                esc_advisor_calls.append(cli.role)
                return AdvisorOutcome(
                    ok=True,
                    advisor_role=cli.role,
                    verdict="escalate_execution",
                    reason_code="advisor_escalated",
                    duration_sec=0.8,
                    root_cause="needs stronger role",
                )

            run3 = store.create_run(
                project_id=proj_id,
                title="stage2-escalate",
                scope="s",
                lead_role="codex",
                approval_mode="auto",
                base_commit=base,
                cards=[{
                    "cardId": "c3", "role": "opencode", "title": "fix add", "summary": "keep add",
                    "paths": ["src/app.py"],
                    "verifyCommands": ["python -m unittest tests/test_app.py"],
                    "maxAttempts": 2,
                }],
            )
            sched3 = DispatchScheduler(
                store, rt, root / "d3",
                quota_bridge=_FakeQuotaBridge({"opencode": 80.0, "codex": 80.0}),
                clis=clis,
                worker_runner=_worker_esc,
                advisor_runner=_advisor_escalates,
                advisor_contract_verifier=lambda _c: (True, "ok"),
            )
            sched3.start()
            try:
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline:
                    d = store.get_run_detail(run3["taskRef"])
                    if d["status"] in ("ready_to_accept", "failed"):
                        break
                    time.sleep(0.1)
                d = store.get_run_detail(run3["taskRef"])
                self.assertEqual(d["status"], "ready_to_accept")
                # opencode ran Turn 0 + Turn 1, advisor escalated once, then Stage 3 rotated to codex
                self.assertEqual(esc_advisor_calls, ["codex"])
                self.assertEqual(attempt_roles, ["opencode", "opencode", "codex"])
            finally:
                sched3.stop()
            store.cancel_run(run3["taskRef"])

            # Case 4 (P2-3): Worker returning NO reusable session_id MUST NOT trigger cold Stage 1/2 retries or advisor consult
            cold_calls = {"worker": 0, "advisor": 0}

            def _worker_no_sid(cli, *, workspace, prompt, **kwargs):
                cold_calls["worker"] += 1
                (workspace / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
                return WorkerRunOutcome(completed=True, exit_code=0, session_id="", summary="no sid")

            def _advisor_count(*args, **kwargs):
                cold_calls["advisor"] += 1
                return AdvisorOutcome(ok=True, advisor_role="codex", verdict="patch_plan", reason_code="advisor_patch_plan", plan_text="p")

            run4 = store.create_run(
                project_id=proj_id,
                title="cold-no-sid",
                scope="s",
                lead_role="codex",
                approval_mode="auto",
                base_commit=base,
                cards=[{
                    "cardId": "c4", "role": "opencode", "title": "fix add", "summary": "keep add",
                    "paths": ["src/app.py"],
                    "verifyCommands": ["python -m unittest tests/test_app.py"],
                    "maxAttempts": 1,
                }],
            )
            sched4 = DispatchScheduler(
                store, rt, root / "d4",
                quota_bridge=_FakeQuotaBridge({"opencode": 80.0, "codex": 80.0}),
                clis=clis,
                worker_runner=_worker_no_sid,
                advisor_runner=_advisor_count,
                advisor_contract_verifier=lambda _c: (True, "ok"),
            )
            sched4.start()
            try:
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline:
                    d = store.get_run_detail(run4["taskRef"])
                    if d["status"] in ("ready_to_accept", "failed"):
                        break
                    time.sleep(0.1)
                self.assertEqual(cold_calls["worker"], 1)
                self.assertEqual(cold_calls["advisor"], 0)
            finally:
                sched4.stop()
            store.cancel_run(run4["taskRef"])


class TestV033LiveActivityExtraction(unittest.TestCase):
    def test_all_six_roles_extract_phase_action_and_redact_secrets(self) -> None:
        ws = Path(r"D:\Teamup\data\worktrees\TASK-1\c1")
        cases = [
            ("codex", {"type": "item.started", "item": {"type": "command_execution", "command": "pytest tests/test_app.py"}}, "testing", True),
            ("codex", {"type": "item.started", "item": {"type": "file_change", "changes": [{"path": "src/app.py"}]}}, "editing", True),
            ("antigravity", {"event": "tool_call", "name": "read_file", "arguments": {"Path": r"D:\Teamup\data\worktrees\TASK-1\c1\src\app.py"}}, "reading", True),
            ("opencode", {"type": "tool_use", "part": {"tool": "edit", "state": {"input": {"filePath": "src/app.py"}}}}, "editing", True),
            ("kimicode", {"role": "assistant", "tool_calls": [{"function": {"name": "Shell", "arguments": '{"command": "tsc --noEmit"}'}}]}, "testing", True),
            ("zcode", {"type": "part.started", "payload": {"tool": "write_file", "input": {"path": "src/app.py"}}}, "editing", True),
            ("dsh", {"type": "tool_call", "name": "run_command", "arguments": {"command": "curl -H 'Authorization: Bearer secret_token_1234567890' http://x"}}, "running_cmd", True),
        ]
        for role, ev, expected_phase, expected_tool in cases:
            res = extract_live_activity(role, ev, ws)
            self.assertIsNotNone(res, f"role={role}")
            assert res is not None
            phase, action, is_tool = res
            self.assertEqual(phase, expected_phase, f"role={role} got {res}")
            self.assertEqual(is_tool, expected_tool, f"role={role}")
            self.assertNotIn("secret_token_1234567890", action)
            self.assertNotIn(r"D:\Teamup\data\worktrees", action)

        # Adversarial regressions: malformed dsh item, quoted/non-Bearer/hyphenated/CLI-flag secrets,
        # AGY step_update, Kimi multi-tool count, sibling/duplicate ws paths, and split UTF-8 chunks
        res_bad_dsh = extract_live_activity("dsh", {"type": "item.started", "item": "not-a-dict"}, ws)
        self.assertIsNotNone(res_bad_dsh)
        res_hdr = extract_live_activity(
            "codex",
            {
                "type": "item.started",
                "item": {
                    "type": "command_execution",
                    "command": (
                        "curl -H 'Authorization: Token tok_secret_99' -H 'X-API-Key: k_secret_88' "
                        "-H 'Cookie: session=cookie_secret_44' -u 'admin:pass 77' "
                        "--token \"quoted_tok_66\"'adj_suffix_33' --password 'single_pwd_55' http://x"
                    ),
                },
            },
            ws,
        )
        assert res_hdr is not None
        self.assertEqual(res_hdr, ("running_cmd", "执行命令 (curl)", 1))
        for leaked in ("tok_secret_99", "k_secret_88", "cookie_secret_44", "admin:pass", "pass 77", "quoted_tok_66", "adj_suffix_33", "single_pwd_55"):
            self.assertNotIn(leaked, res_hdr[1])

        # P1-2: Quoted env assignment prefix must NEVER leak a value fragment as apparent program name
        res_env_q = extract_live_activity(
            "codex",
            {"type": "item.started", "item": {"type": "command_execution", "command": 'MY_ENV="alpha leaked_frag" curl http://example.com'}},
            ws,
        )
        assert res_env_q is not None
        self.assertNotIn("leaked_frag", res_env_q[1])
        self.assertNotIn("alpha", res_env_q[1])

        # P2-4: AGY step_update thought & agent_response frames
        agy_think = extract_live_activity("antigravity", {"event": "step_update", "step_update": {"step_type": "thought", "text_delta": "analyzing"}}, ws)
        self.assertEqual(agy_think, ("thinking", "思考实现方案", 0))
        agy_resp = extract_live_activity("antigravity", {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "done"}}, ws)
        self.assertEqual(agy_resp, ("responding", "输出执行摘要", 0))

        # P2-6: Kimi multi-tool call frame counts distinct tool_calls
        kimi_multi = extract_live_activity(
            "kimicode",
            {
                "role": "assistant",
                "tool_calls": [
                    {"id": "tc-1", "function": {"name": "ReadFile", "arguments": '{"path":"a.py"}'}},
                    {"id": "tc-2", "function": {"name": "ReadFile", "arguments": '{"path":"b.py"}'}},
                ],
            },
            ws,
        )
        assert kimi_multi is not None
        self.assertEqual(kimi_multi[2], 2)

        # P2-5: Split UTF-8 multibyte Chinese filename across raw stdout byte chunks produces 0 replacement chars
        seen_actions: list[str] = []
        raw_line = (json.dumps({"type": "tool_use", "part": {"tool": "read", "state": {"input": {"filePath": "中文模块/核心文件.py"}}}}, ensure_ascii=False) + "\n").encode("utf-8")
        split_at = raw_line.index("中".encode("utf-8")) + 1  # split mid-character!
        with patch("teamupd.workers.run_headless_process") as mock_proc:
            def _fake_headless(argv, cwd, **kwargs):
                cb_out = kwargs.get("on_output")
                cb_prog = kwargs.get("on_progress")
                if cb_out:
                    cb_out("stdout", raw_line[:split_at])
                    cb_out("stdout", raw_line[split_at:])
                if cb_prog:
                    cb_prog({"pid": 123, "cpuSeconds": 0.1, "outputBytes": len(raw_line), "fsChanges": 0})
                from types import SimpleNamespace
                return SimpleNamespace(status="exited", exit_code=0, stdout=raw_line, stderr=b"")
            mock_proc.side_effect = _fake_headless
            run_worker_cli(
                HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready"),
                workspace=ws,
                prompt="hi",
                on_progress=lambda p: seen_actions.append(str(p.get("currentAction") or "")),
            )
        self.assertTrue(seen_actions)
        self.assertIn("中文模块/核心文件.py", seen_actions[-1])
        self.assertNotIn("\ufffd", seen_actions[-1])

        # Sibling path c10 must NOT be corrupted to 0/src/app.py, and duplicate c1 paths must both be stripped
        res_sib = extract_live_activity("antigravity", {"event": "tool_call", "name": "read_file", "arguments": {"Path": r"D:\Teamup\data\worktrees\TASK-1\c10\src\app.py"}}, ws)
        assert res_sib is not None
        self.assertIn("c10/src/app.py", res_sib[1])
        res_dup = extract_live_activity("codex", {"type": "item.started", "item": {"type": "command_execution", "command": r"cp D:\Teamup\data\worktrees\TASK-1\c1\a.py D:\Teamup\data\worktrees\TASK-1\c1\b.py"}}, ws)
        assert res_dup is not None
        self.assertNotIn("worktrees", res_dup[1])
        # Unparsed JSON argument string must NOT be dumped raw into activity text
        res_raw_json = extract_live_activity("kimicode", {"role": "assistant", "tool_calls": [{"function": {"name": "Shell", "arguments": '{"secret":"leak_me_123"'}}]}, ws)
        assert res_raw_json is not None
        self.assertNotIn("leak_me_123", res_raw_json[1])

    def test_workbench_js_real_render_and_advisor_ingest(self) -> None:
        """P1-1: Real Node.js execution regression proving renderTaskChatHistory does NOT throw ReferenceError: kind is not defined."""
        node_script = r"""
const fs = require('fs');
const vm = require('vm');
const jsPath = process.argv[1];
const code = fs.readFileSync(jsPath, 'utf8');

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
    addEventListener() {},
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
const bodyEl = mkEl('body');
const doc = {
  body: bodyEl,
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

const win = {
  document: doc,
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  location: { origin: 'http://127.0.0.1:8766', href: 'http://127.0.0.1:8766/', search: '', pathname: '/' },
  history: { replaceState() {}, pushState() {} },
  navigator: { clipboard: { writeText: async () => {} } },
  SANYUAN_SAMPLE: {
    snapshotAt: '2026-12-11T15:00:00Z',
    task: { taskId: 'TASK-RENDER1', title: 'demo', stage: 'ready_to_accept', leadRole: 'codex' },
    agents: [
      { id: 'codex', role: 'codex', name: 'Codex', state: 'idle' },
      { id: 'opencode', role: 'opencode', name: 'OpenCode', state: 'idle' },
    ],
  },
  fetch: async () => ({ ok: true, status: 200, json: async () => ({ ok: true }), text: async () => '{}' }),
  EventSource: function () { this.addEventListener = () => {}; this.close = () => {}; },
  setTimeout: () => 0,
  clearTimeout: () => {},
  setInterval: () => 0,
  clearInterval: () => {},
  requestAnimationFrame: (fn) => { if (typeof fn === 'function') fn(); return 0; },
  addEventListener() {},
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  console,
  AbortSignal,
  AbortController,
  URL,
  URLSearchParams,
  Intl,
  Date,
  Math,
  JSON,
  Set,
  Map,
  Array,
  Object,
  Number,
  String,
  Boolean,
  RegExp,
  Error,
  Promise,
};
win.window = win;
win.self = win;

// Inject an active confirm + advisor_consult test hook right before the IIFE closes
const idx = code.lastIndexOf('})();');
if (idx < 0) throw new Error('IIFE end not found');
const probe = `
  window.__V033_PROBE__ = function() {
    const task = {
      id: 't-live-1',
      liveTaskId: 'TASK-RENDER1',
      title: 'demo',
      cards: {},
      events: [
        { kind: 'lead-summary', actionKind: 'confirm', summaryText: 'ready to confirm', statusLabel: '待确认' },
      ],
    };
    const ingested = ingestChatRecord(task, {
      id: 'evt-adv-1',
      kind: 'advisor_consult',
      senderRole: 'codex',
      text: '只读顾问 codex 会诊 c1：已给出精确修补方案',
      meta: { cardId: 'c1', advisorRole: 'codex', workerRole: 'opencode', verdict: 'patch_plan' },
      ts: '2026-12-11T15:00:01Z',
    });
    const fakeHistory = document.createElement('ul');
    const origHistory = byId_chatHistory;
    // Call real renderTaskChatHistory via exposed task
    renderTaskChatHistory(task);
    const liveStr = formatLiveProgressLine({ phase: 'advising', currentAction: '只读顾问会诊中 (codex)', toolCallCount: 3, elapsedSec: 12 });
    const protoSafe = formatLiveProgressLine({ phase: 'toString', currentAction: 'ok' });
    return {
      ingested,
      advisorMutatedCards: Boolean(task.cards && task.cards.codex),
      advisorEvent: task.events.find((e) => e.badgeText && e.badgeText.includes('只读顾问会诊')),
      liveStr,
      protoSafe,
    };
  };
`;
// Avoid referencing nonexistent byId_chatHistory
const cleanProbe = probe.replace('const origHistory = byId_chatHistory;', '');
const patched = code.slice(0, idx) + cleanProbe + code.slice(idx);
const ctx = vm.createContext(win);
vm.runInContext(patched, ctx);
const res = win.__V033_PROBE__();
if (!res.ingested) throw new Error('advisor_consult was not ingested');
if (res.advisorMutatedCards) throw new Error('advisor_consult mutated task.cards');
if (!res.advisorEvent || res.advisorEvent.canDiff !== false) throw new Error('advisor event canDiff must be false');
if (!res.liveStr.includes('工具 3 次')) throw new Error('liveStr missing tool count: ' + res.liveStr);
if (res.protoSafe.includes('native code')) throw new Error('prototype lookup leaked: ' + res.protoSafe);
console.log('WORKBENCH_RENDER_PROBE_OK');
"""
        proc = subprocess.run(
            ["node", "-e", node_script, str(REPO_ROOT / "window" / "kimi_vendor" / "workbench.js")],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("WORKBENCH_RENDER_PROBE_OK", proc.stdout)

    def test_version_anchor_is_v033(self) -> None:
        self.assertEqual(VERSION, "0.6.0")
        self.assertEqual(DEPLOYMENT_ID, "TEAMUP-V060-LOCAL")


if __name__ == "__main__":
    unittest.main()
