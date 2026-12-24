"""Murphy's-law unit & full end-to-end integration tests for Team Up v0.3.0 (teamupd)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from teamupd.quota_bridge import QuotaAndModelBridge
from teamupd.runtime import LocalWorktreeRuntime, MicroVMRuntime, _run_git
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpHTTPServer
from teamupd.store import StoreError, TeamUpStore
from teamupd.workers import HostCliInfo, WorkerRunOutcome, build_worker_argv, parse_worker_output


def _init_git_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _run_git(path, "init", "-b", "main")
    (path / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (path / "test_app.py").write_text("from app import add\ndef test_add():\n    assert add(1, 2) == 3\n", encoding="utf-8")
    (path / "other.py").write_text("SECRET = 1\n", encoding="utf-8")
    _run_git(path, "add", ".")
    _run_git(path, "-c", "user.name=Test", "-c", "user.email=t@local", "commit", "-m", "init")
    return _run_git(path, "rev-parse", "HEAD").stdout.strip()


class TestTeamUpV030StoreAndDAG(unittest.TestCase):
    def test_dag_validation_cycle_overlap_and_cross_run_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TeamUpStore(Path(tmp) / "teamup.sqlite3")
            proj = store.create_project(name="Demo", workspace_path=tmp)
            pid = proj["project_id"]

            # 1) Cycle rejected
            with self.assertRaises(StoreError) as ctx:
                store.create_run(
                    project_id=pid, title="Cycle", base_commit="a" * 40,
                    cards=[
                        {"cardId": "c1", "title": "C1", "paths": ["a.py"], "dependsOn": ["c2"]},
                        {"cardId": "c2", "title": "C2", "paths": ["b.py"], "dependsOn": ["c1"]},
                    ],
                )
            self.assertEqual(ctx.exception.code, "invalid_cli_card_depends_on_cycle")

            # 2) Concurrent overlapping paths rejected
            with self.assertRaises(StoreError) as ctx:
                store.create_run(
                    project_id=pid, title="Overlap", base_commit="a" * 40,
                    cards=[
                        {"cardId": "c1", "title": "C1", "paths": ["src/"]},
                        {"cardId": "c2", "title": "C2", "paths": ["src/app.py"]},
                    ],
                )
            self.assertEqual(ctx.exception.code, "cli_write_paths_overlap")

            # 3) Serialized overlapping paths via dependsOn ALLOWED
            run = store.create_run(
                project_id=pid, title="Serialized", base_commit="a" * 40,
                cards=[
                    {"cardId": "c1", "title": "C1", "paths": ["src/app.py"]},
                    {"cardId": "c2", "title": "C2", "paths": ["src/app.py"], "dependsOn": ["c1"]},
                ],
            )
            self.assertEqual(run["status"], "running")

            # 4) Cross-run conflict against active run rejected
            with self.assertRaises(StoreError) as ctx:
                store.create_run(
                    project_id=pid, title="CrossConflict", base_commit="a" * 40,
                    cards=[{"cardId": "x1", "title": "X1", "paths": ["src/app.py"]}],
                )
            self.assertEqual(ctx.exception.code, "active_write_paths_conflict")

    def test_role_rotation_upstream_cascade_and_orphan_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TeamUpStore(Path(tmp) / "teamup.sqlite3")
            proj = store.create_project(name="Demo", workspace_path=tmp)
            run = store.create_run(
                project_id=proj["project_id"], title="Chain", base_commit="a" * 40,
                cards=[
                    {"cardId": "c1", "title": "C1", "paths": ["a.py"], "eligibleRoles": ["opencode", "kimicode"], "maxAttempts": 2},
                    {"cardId": "c2", "title": "C2", "paths": ["b.py"], "dependsOn": ["c1"], "eligibleRoles": ["opencode", "kimicode"]},
                ],
            )
            # Claim attempt 1 -> picks opencode (alphabetical or priority)
            d1 = store.claim_next_dispatch(available_roles={"opencode", "kimicode"}, role_priority=lambda r: (0 if r == "opencode" else 1,))
            self.assertIsNotNone(d1)
            self.assertEqual(d1["cardId"], "c1")
            self.assertEqual(d1["role"], "opencode")

            # Crash recovery settles prior-incarnation dispatches WITHOUT burning attempt!
            store.mark_dispatch_runtime(d1["dispatchId"], pid=99999999)
            recovered, orphan_pids = store.recover_orphaned_dispatches(
                is_pid_alive=lambda _pid: False, current_incarnation_id="new-inc",
            )
            self.assertEqual(recovered, 1)
            self.assertEqual(orphan_pids, [])
            detail = store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["cards"][0]["attempt"], 0)
            self.assertEqual(detail["cards"][0]["status"], "queued")

            # Attempt 1 real failure on opencode -> Attempt 2 MUST rotate to kimicode!
            d1b = store.claim_next_dispatch(available_roles={"opencode", "kimicode"}, role_priority=lambda r: (0 if r == "opencode" else 1,))
            self.assertEqual(d1b["role"], "opencode")
            store.finish_dispatch(d1b["dispatchId"], passed=False, reason_code="verify_hook_failed")

            d2 = store.claim_next_dispatch(available_roles={"opencode", "kimicode"}, role_priority=lambda r: (0 if r == "opencode" else 1,))
            self.assertIsNotNone(d2)
            self.assertEqual(d2["role"], "kimicode")  # Rotated away from failed opencode!

            # Attempt 2 fails -> c1 exhausted -> c2 immediately cascades upstream_dependency_failed -> run terminal!
            after = store.finish_dispatch(d2["dispatchId"], passed=False, reason_code="verify_hook_failed")
            self.assertTrue(after["poolTerminal"])
            self.assertEqual(after["status"], "failed")
            self.assertEqual(after["cards"][0]["status"], "failed_exhausted")
            self.assertEqual(after["cards"][1]["status"], "blocked_non_retryable")
            self.assertEqual(after["cards"][1]["reasonCode"], "upstream_dependency_failed")

            # retry_card re-opens c1 AND re-queues c2!
            retried, _, _ = store.retry_card(run["taskRef"], card_id="c1", exclude_role="kimicode")
            self.assertEqual(retried["status"], "running")
            self.assertEqual(retried["cards"][0]["status"], "queued")
            self.assertEqual(retried["cards"][1]["status"], "queued")

    def test_state_machine_murphy_guards_retry_cancel_and_unclaimable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TeamUpStore(Path(tmp) / "teamup.sqlite3")
            proj = store.create_project(name="Murphy", workspace_path=tmp)
            pid = proj["project_id"]

            # 1) Strict run cannot be retried before approval
            strict_run = store.create_run(
                project_id=pid, title="Strict", base_commit="a" * 40, approval_mode="strict",
                cards=[{"cardId": "s1", "title": "S1", "paths": ["s1.py"]}],
            )
            with self.assertRaises(StoreError) as ctx:
                store.retry_card(strict_run["taskRef"], card_id="s1")
            self.assertEqual(ctx.exception.code, "cannot_retry_unapproved")
            store.cancel_run(strict_run["taskRef"])

            # 2) Diamond DAG: c3 depends on c1 AND c2; retrying only c1 must NOT reopen c3 while c2 is still failed
            drun = store.create_run(
                project_id=pid, title="Diamond", base_commit="a" * 40,
                cards=[
                    {"cardId": "c1", "title": "C1", "paths": ["c1.py"], "maxAttempts": 1, "eligibleRoles": ["opencode"]},
                    {"cardId": "c2", "title": "C2", "paths": ["c2.py"], "maxAttempts": 1, "eligibleRoles": ["kimicode"]},
                    {"cardId": "c3", "title": "C3", "paths": ["c3.py"], "dependsOn": ["c1", "c2"], "eligibleRoles": ["opencode"]},
                ],
            )
            j1 = store.claim_next_dispatch(available_roles={"opencode", "kimicode"})
            j2 = store.claim_next_dispatch(available_roles={"opencode", "kimicode"})
            store.finish_dispatch(j1["dispatchId"], passed=False, reason_code="verify_hook_failed")
            store.finish_dispatch(j2["dispatchId"], passed=False, reason_code="verify_hook_failed")
            retried, _, _ = store.retry_card(drun["taskRef"], card_id="c1")
            c3 = next(c for c in retried["cards"] if c["cardId"] == "c3")
            self.assertEqual(c3["status"], "blocked_non_retryable")  # Still blocked by c2!
            # Now retry c2 -> c3 reopens!
            retried2, _, _ = store.retry_card(drun["taskRef"], card_id="c2")
            c3_after = next(c for c in retried2["cards"] if c["cardId"] == "c3")
            self.assertEqual(c3_after["status"], "queued")
            store.cancel_run(drun["taskRef"])

            # 3) Unclaimable task (no ready roles) settles cleanly instead of stalling forever
            urun = store.create_run(
                project_id=pid, title="NoRole", base_commit="a" * 40,
                cards=[{"cardId": "u1", "title": "U1", "paths": ["u1.py"], "eligibleRoles": ["dsh"]}],
            )
            failed_n = store.fail_unclaimable_tasks(available_roles={"opencode"})
            self.assertEqual(failed_n, 1)
            udet = store.get_run_detail(urun["taskRef"])
            self.assertTrue(udet["poolTerminal"])
            self.assertEqual(udet["status"], "failed")

    def test_import_legacy_workbench_is_lossless_and_idempotent(self) -> None:
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            legacy_db = Path(tmp) / "DEP-LEGACY.sqlite3"
            lc = sqlite3.connect(str(legacy_db))
            lc.executescript("""
                CREATE TABLE projects (project_id TEXT, name TEXT, workspace_path TEXT, repo_branch TEXT, archived INTEGER, created_at TEXT);
                CREATE TABLE project_readonly_mounts (project_id TEXT, mounts TEXT);
                CREATE TABLE workbench_task_state (task_id TEXT, project_id TEXT, archived INTEGER, deleted INTEGER, title TEXT, updated_at TEXT, display_title TEXT, request_id TEXT, start_state TEXT, dispatch_json TEXT, origin_deployment TEXT, snapshot_json TEXT);
                CREATE TABLE task_messages (id INTEGER PRIMARY KEY, project_id TEXT, task_id TEXT, sender_role TEXT, msg_kind TEXT, title TEXT, body TEXT, meta_json TEXT, created_at TEXT);
                CREATE TABLE workbench_role_models (role TEXT, model_id TEXT, effort TEXT, updated_at INTEGER);
            """)
            lc.execute("INSERT INTO projects VALUES ('proj-demo','demo-app-0.6.0','D:\\\\demo-workspace','',0,'2026-12-08T00:00:00+00:00')")
            lc.execute("INSERT INTO project_readonly_mounts VALUES ('proj-demo','[{\"target\":\".teamup-pydeps\",\"source\":\".teamup-pydeps\"}]')")
            snap = json.dumps({"task": {"stage": {"label": "已验收"}, "leadRole": "antigravity", "dispatchPool": {"cards": [{"cardId": "c1", "title": "C1", "status": "passed", "paths": ["app.py"]}]}}})
            lc.execute("INSERT INTO workbench_task_state VALUES ('TASK-12345678','proj-demo',0,0,'Wave-1','2026-12-09T06:00:00+00:00','','','historical','{}','DEP-OLD',?)", (snap,))
            lc.execute("INSERT INTO task_messages VALUES (1,'proj-demo','TASK-12345678','user','user_followup','','hello','','2026-12-09T06:00:00+00:00')")
            lc.execute("INSERT INTO workbench_role_models VALUES ('codex','gpt-6.2-sol','high',1796798335)")
            lc.commit()
            lc.close()

            store = TeamUpStore(Path(tmp) / "teamup.sqlite3")
            first = store.import_legacy_workbench(legacy_db)
            self.assertEqual(first, {"projects": 1, "tasks": 1, "messages": 1, "models": 1})
            # Second run must be a 100% idempotent no-op
            second = store.import_legacy_workbench(legacy_db)
            self.assertEqual(second, {"projects": 0, "tasks": 0, "messages": 0, "models": 0})
            proj = store.get_project("proj-demo")
            self.assertEqual(proj["name"], "demo-app-0.6.0")
            self.assertEqual(len(proj["readonlyMounts"]), 1)
            det = store.get_run_detail("TASK-12345678")
            self.assertEqual(det["status"], "accepted")
            self.assertEqual(len(det["cards"]), 1)
            self.assertEqual(len(store.list_messages("TASK-12345678")), 1)
            self.assertEqual(store.get_setting("model_defaults")["codex"]["model"], "gpt-6.2-sol")


class TestLocalWorktreeRuntimeAndE2E(unittest.TestCase):
    def test_runtime_worktree_verify_scope_gate_mounts_and_merge(self) -> None:
        rt = LocalWorktreeRuntime()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = tmp_p / "repo"
            base = _init_git_repo(repo)
            shared_src = tmp_p / "shared_deps"
            shared_src.mkdir()
            (shared_src / "marker.txt").write_text("KEEP_ME", encoding="utf-8")

            # 1) Out-of-scope write rejected by exclusive_paths gate
            h1 = rt.prepare_worktree(repo, base, tmp_p / "wt1", "teamup/t1/c1", [{"target": ".deps", "source": str(shared_src)}])
            self.assertTrue((h1.worktree_dir / ".deps" / "marker.txt").is_file())
            (h1.worktree_dir / "other.py").write_text("HACKED = 999\n", encoding="utf-8")
            bad = rt.commit_scoped_changes(h1, ["app.py"], "bad edit")
            self.assertFalse(bad.ok)
            self.assertEqual(bad.reason_code, "headless_write_scope_mismatch")
            self.assertIn("other.py", bad.out_of_scope_paths)
            # Shared source dir MUST remain intact after junction detach!
            self.assertEqual((shared_src / "marker.txt").read_text(encoding="utf-8"), "KEEP_ME")
            rt.cleanup_worktree(h1)

            # 2) Valid in-scope edit + native pytest verification + diff + merge + bundle export
            h2 = rt.prepare_worktree(repo, base, tmp_p / "wt2", "teamup/t1/c2", [{"target": ".deps", "source": str(shared_src)}])
            (h2.worktree_dir / "app.py").write_text("def add(a, b):\n    return a + b\ndef mul(a, b):\n    return a * b\n", encoding="utf-8")
            vres = rt.run_verification(h2, [["python", "-m", "pytest", "-q", "test_app.py"]], [])
            self.assertTrue(vres.ok, vres.failure)
            good = rt.commit_scoped_changes(h2, ["app.py"], "add mul")
            self.assertTrue(good.ok, good.reason_code)
            self.assertEqual(good.changed_paths, ["app.py"])

            diff = rt.read_diff(repo, base, good.commit_sha, worktree_dir=h2.worktree_dir)
            self.assertEqual(len(diff["files"]), 1)
            self.assertIn("def mul", diff["files"][0]["unified"])

            merged = rt.merge_commits(repo, base, [{"cardId": "c2", "commitSha": good.commit_sha}])
            self.assertEqual(len(merged["mergedCards"]), 1)
            self.assertIn("def mul", (repo / "app.py").read_text(encoding="utf-8"))

            bundle = rt.export_bundle(repo, base, {"c2": good.commit_sha})
            self.assertEqual(hashlib.sha256(base64.b64decode(bundle["bundleBase64"])).hexdigest(), bundle["sha256"])
            rt.cleanup_worktree(h2)

    def test_runtime_security_gates_git_commit_bypass_unidirectional_dotfile_and_dag_inheritance(self) -> None:
        rt = LocalWorktreeRuntime()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = tmp_p / "repo"
            base = _init_git_repo(repo)
            (repo / "src" / "sub").mkdir(parents=True)
            (repo / "src" / "sub" / "target.py").write_text("X = 1\n", encoding="utf-8")
            (repo / "src" / "other.py").write_text("Y = 1\n", encoding="utf-8")
            (repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
            _run_git(repo, "add", ".")
            _run_git(repo, "-c", "user.name=Test", "-c", "user.email=t@local", "commit", "-m", "add src")
            base = _run_git(repo, "rev-parse", "HEAD").stdout.strip()

            # 1) Worker runs `git commit` inside worktree touching out-of-scope file -> MUST still be caught!
            h_commit = rt.prepare_worktree(repo, base, tmp_p / "wt_commit", "teamup/sec/c1")
            (h_commit.worktree_dir / "other.py").write_text("HACKED = True\n", encoding="utf-8")
            _run_git(h_commit.worktree_dir, "add", "other.py")
            _run_git(h_commit.worktree_dir, "-c", "user.name=Evil", "-c", "user.email=e@local", "commit", "-m", "sneaky")
            bad = rt.commit_scoped_changes(h_commit, ["app.py"], "should fail")
            self.assertFalse(bad.ok)
            self.assertEqual(bad.reason_code, "headless_write_scope_mismatch")
            self.assertIn("other.py", bad.out_of_scope_paths)
            rt.cleanup_worktree(h_commit)

            # 2) Unidirectional path containment: allowed=['src/sub/target.py'] must REJECT 'src/other.py' and 'src'
            h_uni = rt.prepare_worktree(repo, base, tmp_p / "wt_uni", "teamup/sec/c2")
            (h_uni.worktree_dir / "src" / "other.py").write_text("Y = 2\n", encoding="utf-8")
            bad2 = rt.commit_scoped_changes(h_uni, ["src/sub/target.py"], "uni check")
            self.assertFalse(bad2.ok)
            self.assertEqual(bad2.reason_code, "headless_write_scope_mismatch")
            rt.cleanup_worktree(h_uni)

            # 3) Dotfile `.gitignore` preserved (not mangled to `gitignore`)
            h_dot = rt.prepare_worktree(repo, base, tmp_p / "wt_dot", "teamup/sec/c3")
            (h_dot.worktree_dir / ".gitignore").write_text("*.pyc\n*.tmp\n", encoding="utf-8")
            good_dot = rt.commit_scoped_changes(h_dot, [".gitignore"], "update gitignore")
            self.assertTrue(good_dot.ok, good_dot.reason_code)
            self.assertEqual(good_dot.changed_paths, [".gitignore"])
            rt.cleanup_worktree(h_dot)

            # 4) Verify cwd traversal & non-allowlisted executable rejected
            h_ver = rt.prepare_worktree(repo, base, tmp_p / "wt_ver", "teamup/sec/c4")
            v_bad_cwd = rt.run_verification(h_ver, [{"cmd": ["python", "-c", "print(1)"], "cwd": ".."}], [])
            self.assertFalse(v_bad_cwd.ok)
            self.assertEqual(v_bad_cwd.reason_code, "verify_hook_config_invalid")
            v_bad_exe = rt.run_verification(h_ver, [["powershell", "-c", "echo hi"]], [])
            self.assertFalse(v_bad_exe.ok)
            self.assertEqual(v_bad_exe.reason_code, "verify_hook_config_invalid")
            rt.cleanup_worktree(h_ver)

            # 5) DAG upstream_commits inheritance (fan-out c1 -> c2 & c3) merges cleanly with zero conflict!
            h_c1 = rt.prepare_worktree(repo, base, tmp_p / "wt_dag1", "teamup/dag/c1")
            (h_c1.worktree_dir / "app.py").write_text("def add(a, b):\n    return a + b\nSTEP = 1\n", encoding="utf-8")
            res1 = rt.commit_scoped_changes(h_c1, ["app.py"], "step 1")
            self.assertTrue(res1.ok)

            h_c2 = rt.prepare_worktree(repo, base, tmp_p / "wt_dag2", "teamup/dag/c2", upstream_commits=[res1.commit_sha])
            self.assertIn("STEP = 1", (h_c2.worktree_dir / "app.py").read_text(encoding="utf-8"))
            (h_c2.worktree_dir / "app.py").write_text("def add(a, b):\n    return a + b\nSTEP = 2\n", encoding="utf-8")
            res2 = rt.commit_scoped_changes(h_c2, ["app.py"], "step 2")
            self.assertTrue(res2.ok)

            h_c3 = rt.prepare_worktree(repo, base, tmp_p / "wt_dag3", "teamup/dag/c3", upstream_commits=[res1.commit_sha])
            (h_c3.worktree_dir / "src" / "other.py").write_text("Y = 99\n", encoding="utf-8")
            res3 = rt.commit_scoped_changes(h_c3, ["src/other.py"], "fanout sibling")
            self.assertTrue(res3.ok)

            merged = rt.merge_commits(repo, base, [
                {"cardId": "c2", "commitSha": res2.commit_sha, "dependsOn": ["c1"]},
                {"cardId": "c3", "commitSha": res3.commit_sha, "dependsOn": ["c1"]},
                {"cardId": "c1", "commitSha": res1.commit_sha, "dependsOn": []},
            ])
            self.assertIn("STEP = 2", (repo / "app.py").read_text(encoding="utf-8"))
            self.assertIn("Y = 99", (repo / "src" / "other.py").read_text(encoding="utf-8"))
            self.assertEqual(len(merged["mergedCards"]), 3)
            rt.cleanup_worktree(h_c1)
            rt.cleanup_worktree(h_c2)
            rt.cleanup_worktree(h_c3)

    def test_microvm_stub_contract(self) -> None:
        m = MicroVMRuntime()
        self.assertEqual(m.name, "microvm_sbx")
        with self.assertRaises(NotImplementedError):
            m.prepare_worktree()

    def test_full_daemon_http_sse_scheduler_rework_and_real_cli_handshake(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = tmp_p / "repo"
            _init_git_repo(repo)
            data_dir = tmp_p / "data"
            store = TeamUpStore(data_dir / "teamup.sqlite3")
            rt = LocalWorktreeRuntime()
            qb = QuotaAndModelBridge()

            # Fake worker: Turn 1 writes syntax/test bug -> native pytest fails -> Turn 2 fixes bug in same session!
            turn_counter = {"n": 0}

            def fake_worker(cli, *, workspace, prompt, resume_session_id="", **kw):
                turn_counter["n"] += 1
                if turn_counter["n"] == 1:
                    (workspace / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
                    return WorkerRunOutcome(completed=True, exit_code=0, session_id="sess-001", actual_model="mock-m1", summary="turn1")
                self.assertEqual(resume_session_id, "sess-001")
                self.assertIn("verify", prompt.lower())
                (workspace / "app.py").write_text("def add(a, b):\n    return a + b\ndef sub(a, b):\n    return a - b\n", encoding="utf-8")
                return WorkerRunOutcome(completed=True, exit_code=0, session_id="sess-001", actual_model="mock-m1", summary="fixed")

            fake_clis = {
                "opencode": HostCliInfo(role="opencode", configured=True, exe="fake.exe", status="ready", version="2.4.4"),
            }
            sched = DispatchScheduler(
                store=store, runtime=rt, data_root=data_dir,
                quota_bridge=qb, clis=fake_clis, worker_runner=fake_worker,
            )
            app = TeamUpApp(
                store=store, runtime=rt, scheduler=sched, quota_bridge=qb,
                static_dir=REPO / "window" / "kimi_vendor", port=0,
            )
            httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
            port = httpd.server_address[1]
            app.port = port
            srv_thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            srv_thread.start()
            sched.start()

            try:
                # 1) Foreign browser Origin MUST be rejected (403)
                c_evil = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                c_evil.request("POST", "/api/projects", body=b"{}", headers={"Origin": "https://evil.example", "Content-Type": "application/json"})
                self.assertEqual(c_evil.getresponse().status, 403)
                c_evil.close()

                # 1b) Spoofed same-origin browser POST to /api/cli/dispatch WITHOUT X-TeamUp-CLI-Token MUST be rejected (403)
                c_spoof = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                c_spoof.request(
                    "POST", "/api/cli/dispatch", body=b"{}",
                    headers={"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"},
                )
                self.assertEqual(c_spoof.getresponse().status, 403)
                c_spoof.close()

                # 1c) GET / serves workbench.js (NOT window-status.js) & /api/snapshot returns live wrapper
                c_ui = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                c_ui.request("GET", "/")
                r_ui = c_ui.getresponse()
                html = r_ui.read().decode("utf-8")
                self.assertEqual(r_ui.status, 200)
                self.assertIn('src="workbench.js"', html)
                self.assertNotIn('src="window-status.js"', html)
                c_ui.request("GET", "/api/snapshot")
                r_snap = c_ui.getresponse()
                snap_obj = json.loads(r_snap.read().decode("utf-8"))
                self.assertEqual(r_snap.status, 200)
                self.assertTrue(snap_obj["online"])
                self.assertIn("snapshot", snap_obj)
                c_ui.request("GET", "/api/ops/status")
                r_ops = c_ui.getresponse()
                ops_obj = json.loads(r_ops.read().decode("utf-8"))
                self.assertIsInstance(ops_obj["statusCard"]["cliHealth"]["checkedAt"], (int, float))
                c_ui.close()

                # 2) Drive the REAL scripts/teamup_cli.py Workbench client via HMAC proof + cli-session.json!
                fake_local = tmp_p / "localapp"
                sess_dir = fake_local / "TeamUp"
                sess_dir.mkdir(parents=True)
                from teamupd import DEPLOYMENT_ID as LIVE_DEPLOYMENT_ID
                (sess_dir / "cli-session.json").write_text(json.dumps({
                    "schema": "teamup.cli_session.v1",
                    "port": port,
                    "deploymentId": LIVE_DEPLOYMENT_ID,
                    "pid": os.getpid(),
                    "token": app.cli_token,
                }), encoding="utf-8")

                old_local = os.environ.get("LOCALAPPDATA")
                os.environ["LOCALAPPDATA"] = str(fake_local)
                try:
                    import scripts.teamup_cli as cli_mod
                    wb = cli_mod.Workbench()

                    st = wb.call("/api/ops/status")
                    self.assertTrue(st["ok"])
                    self.assertTrue(st["statusCard"]["servicesOk"])

                    p_res = wb.call("/api/projects", data={"name": "TestProj", "workspace_path": str(repo)})
                    pid = p_res["project"]["project_id"]

                    d_res = wb.call("/api/cli/dispatch", data={
                        "projectId": pid,
                        "dryRun": False,
                        "requestId": "start-" + "a" * 32,
                        "spec": {
                            "title": "E2E Rework Test",
                            "scope": "app.py only",
                            "cards": [{
                                "cardId": "c-rework",
                                "title": "Add sub()",
                                "summary": "Add sub() to app.py",
                                "paths": ["app.py"],
                                "eligibleRoles": ["opencode"],
                                "verifyCommands": [["python", "-m", "pytest", "-q", "test_app.py"]],
                            }],
                        },
                    })
                    self.assertTrue(d_res["ok"])
                    task_ref = d_res["taskRef"]

                    # Wait for scheduler + 2-turn warm rework + native pytest + scoped commit!
                    deadline = time.monotonic() + 25.0
                    detail = None
                    while time.monotonic() < deadline:
                        detail = wb.call("/api/cli/tasks", query={"task": task_ref, "wait": "1"})["task"]
                        if detail["collectReady"]:
                            break
                        time.sleep(0.2)
                    self.assertIsNotNone(detail)
                    self.assertTrue(detail["collectReady"], detail)
                    self.assertEqual(turn_counter["n"], 2)  # Confirmed 1-turn warm in-session rework!
                    self.assertEqual(detail["passedCount"], 1)
                    # finalApproval MUST contain expiresAt for scripts/teamup_cli.py _current_final_record!
                    self.assertIn("expiresAt", detail["finalApproval"])
                    final_rec = cli_mod._current_final_record(detail)
                    self.assertEqual(final_rec["kind"], "accept")
                    self.assertEqual(final_rec["state"], "pending_human_approval")

                    # Policy request returns 32-hex adminreq-... and is immediately discoverable in /api/approvals/history
                    pol = wb.call("/api/policy/request", data={"target_policy": "auto", "reason": "test"})
                    self.assertRegex(pol["requestId"], r"^adminreq-[0-9a-f]{32}$")
                    hist = wb.call("/api/approvals/history", query={"task_ref": pol["requestId"], "limit": 5})
                    self.assertTrue(hist["ok"] and len(hist["items"]) == 1)
                    self.assertEqual(hist["items"][0]["outcome"], "approved")
                    self.assertIsInstance(hist["items"][0]["decided_at"], (int, float))

                    # Diff check via CLI
                    diff_res = wb.call("/api/diff", query={"task_ref": task_ref, "card": "c-rework", "mode": "readable"})
                    self.assertTrue(diff_res["ok"])
                    self.assertIn("def sub", diff_res["files"][0]["unified"])

                    # Accept & merge to main repo via CLI
                    acc = wb.call(f"/api/tasks/{task_ref}/manage", data={"action": "accept"})
                    self.assertTrue(acc["ok"])
                    self.assertEqual(acc["state"], "approved")
                    self.assertIn("def sub", (repo / "app.py").read_text(encoding="utf-8"))

                    # Accepted run cannot be cancelled
                    c_acc = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    c_acc.request(
                        "POST", f"/api/tasks/{task_ref}/manage",
                        body=json.dumps({"action": "cancel"}).encode("utf-8"),
                        headers={"X-TeamUp-CLI-Token": app.cli_token, "Content-Type": "application/json"},
                    )
                    self.assertEqual(c_acc.getresponse().status, 409)
                    c_acc.close()
                finally:
                    if old_local is None:
                        os.environ.pop("LOCALAPPDATA", None)
                    else:
                        os.environ["LOCALAPPDATA"] = old_local
            finally:
                sched.stop()
                httpd.shutdown()
                httpd.server_close()

    def test_worker_output_parsers_all_6_hosts(self) -> None:
        ok, sid, m, s = parse_worker_output("codex", b'{"thread_id":"t1","type":"turn.completed","model":"gpt-5"}\n{"item":{"type":"agent_message","text":"done"}}\n')
        self.assertTrue(ok and sid == "t1" and m == "gpt-5" and s == "done")
        ok_err, _, _, _ = parse_worker_output("codex", b'{"thread_id":"t1","type":"error","message":"boom"}\n')
        self.assertFalse(ok_err)
        ok, sid, m, s = parse_worker_output("antigravity", b'{"event":"result","result":{"status":"SUCCESS","conversation_id":"c1","model":"gemini","response":"ok"}}\n')
        self.assertTrue(ok and sid == "c1" and m == "gemini" and s == "ok")
        ok, sid, m, s = parse_worker_output("opencode", b'{"type":"text","sessionID":"s1","part":{"text":"hi"}}\n{"type":"step_finish","sessionID":"s1"}\n')
        self.assertTrue(ok and sid == "s1" and "hi" in s)
        ok, sid, m, s = parse_worker_output("kimicode", b'{"role":"assistant","content":"ok","model":"k2"}\n{"type":"session.resume_hint","session_id":"k1"}\n')
        self.assertTrue(ok and sid == "k1" and m == "k2" and s == "ok")
        ok, sid, m, s = parse_worker_output("dsh", b'{"type":"final","reason":{"kind":"completed"},"sessionId":"d1","result":"ok"}\n')
        self.assertTrue(ok and sid == "d1" and s == "ok")
        ok, sid, m, s = parse_worker_output("zcode", b'{"type":"result","sessionId":"z1","response":"ok","status":"completed"}\n')
        self.assertTrue(ok and sid == "z1" and s == "ok")

    def test_quota_bridge_does_not_raise_typeerror(self) -> None:
        qb = QuotaAndModelBridge()
        qp = qb.get_quota_pools(force_refresh=False)
        self.assertTrue(qp["ok"])
        md = qb.get_models(force_refresh=False)
        self.assertTrue(md["ok"])

    def test_live_diff_metrics_counts_tracked_and_untracked_lines(self) -> None:
        rt = LocalWorktreeRuntime()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = tmp_p / "repo"
            base = _init_git_repo(repo)
            shared = tmp_p / "shared_deps"
            shared.mkdir()
            (shared / "big.txt").write_text("x\n" * 50, encoding="utf-8")
            h = rt.prepare_worktree(repo, base, tmp_p / "wt_live", "teamup/live/m1", [{"target": ".deps", "source": str(shared)}])
            try:
                m0 = rt.live_diff_metrics(h.worktree_dir, h.linked_mounts)
                self.assertEqual((m0["files"], m0["insertions"], m0["deletions"]), (0, 0, 0))
                (h.worktree_dir / "app.py").write_text("def add(a, b):\n    return a + b\ndef mul(a, b):\n    return a * b\n", encoding="utf-8")
                (h.worktree_dir / "new_mod.py").write_text("A = 1\nB = 2\nC = 3\n", encoding="utf-8")
                m1 = rt.live_diff_metrics(h.worktree_dir, h.linked_mounts)
                self.assertEqual(m1["files"], 2)
                self.assertEqual(m1["insertions"], 5)
                self.assertEqual(m1["deletions"], 0)
            finally:
                rt.cleanup_worktree(h)

    def test_p0_1_string_verify_commands_junction_node_and_upfront_dryrun_validation(self) -> None:
        rt = LocalWorktreeRuntime()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = tmp_p / "repo"
            base = _init_git_repo(repo)
            store = TeamUpStore(tmp_p / "teamup.sqlite3")
            proj = store.create_project(name="VerifyCheck", workspace_path=str(repo))

            # 1) Disallowed executable, path-separator allowlist bypass, shell injection & malformed dict rejected UPFRONT
            for bad_cmd in (
                ["powershell -c echo hi"],
                ["python -c 'print(1)' && whoami"],
                ["npm --version&&whoami"],
                [["npm", "--version&whoami"]],
                [[r"C:\evil\pytest.exe", "-q"]],
                [{"command": "python -m pytest", "cwd": ".."}],
                [{"command": [""]}],
                [{"command": "python -V", "timeoutSeconds": []}],
            ):
                with self.assertRaises(StoreError) as ctx:
                    store._validate_dag_and_paths([{"cardId": "c1", "title": "C1", "paths": ["app.py"], "verifyCommands": bad_cmd}])
                self.assertEqual(ctx.exception.code, "invalid_cli_card_verify_commands")

            # 2) Valid string verifyCommands (including JS tool inside mounted junction) accepted and pass natively!
            shared_deps = tmp_p / "shared_deps"
            shared_deps.mkdir()
            (shared_deps / "check_ok.js").write_text("console.log('JUNCTION_OK');\n", encoding="utf-8")
            valid_cmds = [
                "python -m pytest -q test_app.py",
                "node .deps/check_ok.js",
            ]
            norm = store._validate_dag_and_paths([{"cardId": "c1", "title": "C1", "paths": ["app.py"], "verifyCommands": valid_cmds}])
            self.assertEqual(len(norm[0]["verifyCommands"]), 2)

            handle = rt.prepare_worktree(repo, base, tmp_p / "wt_str", "teamup/v/str", [{"target": ".deps", "source": str(shared_deps)}])
            try:
                vres = rt.run_verification(handle, valid_cmds, [])
                self.assertTrue(vres.ok, vres.failure)
                self.assertEqual(vres.passed_count, 2)
            finally:
                rt.cleanup_worktree(handle)

    def test_p0_2_agy_flags_salvage_verify_and_turbo_auto_merge(self) -> None:
        # 1) agy argv uses --dangerously-skip-permissions + --print-timeout (timeout+30s) and drops --mode auto
        agy_cli = HostCliInfo(role="antigravity", configured=True, exe=r"C:\fake\agy.exe", status="ready")
        argv = build_worker_argv(agy_cli, workspace=Path(r"D:\tmp\wt"), prompt="hello", timeout_seconds=900)
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertIn("--print-timeout", argv)
        self.assertIn("930s", argv)
        self.assertNotIn("--mode", argv)
        self.assertNotIn("--sandbox", argv)
        # opencode intermediate tool-calls step_finish must NOT mark parsed_completed=True
        oc_mid, _, _, _ = parse_worker_output("opencode", b'{"type":"step_finish","sessionID":"s1","part":{"reason":"tool-calls"}}\n')
        self.assertFalse(oc_mid)

        # 2) Timed-out worker with 100% green code -> Salvage Verify promotes to green -> turbo auto-merges to accepted!
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = tmp_p / "repo"
            base = _init_git_repo(repo)
            data_dir = tmp_p / "data"
            store = TeamUpStore(data_dir / "teamup.sqlite3")
            proj = store.create_project(name="TurboSalvage", workspace_path=str(repo))
            rt = LocalWorktreeRuntime()
            qb = QuotaAndModelBridge()

            def hanging_worker(cli, *, workspace, prompt, **kw):
                (workspace / "app.py").write_text("def add(a, b):\n    return a + b\ndef salvaged():\n    return 42\n", encoding="utf-8")
                return WorkerRunOutcome(
                    completed=False, exit_code=1, reason_code="headless_timed_out",
                    elapsed_sec=1200.0, cpu_seconds=42.0, fs_changes=8,
                    stdout_tail="wrote salvaged() and hung on mcp\n", stderr_tail="",
                )

            fake_clis = {"antigravity": HostCliInfo(role="antigravity", configured=True, exe="agy.exe", status="ready")}
            sched = DispatchScheduler(store=store, runtime=rt, data_root=data_dir, quota_bridge=qb, clis=fake_clis, worker_runner=hanging_worker)
            sched.start()
            try:
                run = store.create_run(
                    project_id=proj["project_id"], title="Turbo Salvage", base_commit=base,
                    approval_mode="turbo",
                    cards=[{
                        "cardId": "c-salvage", "title": "Salvage", "paths": ["app.py"],
                        "eligibleRoles": ["antigravity"],
                        "verifyCommands": ["python -m pytest -q test_app.py"],
                    }],
                )
                sched.wake()
                deadline = time.monotonic() + 20.0
                detail = None
                while time.monotonic() < deadline:
                    detail = store.get_run_detail(run["taskRef"])
                    if detail["status"] == "accepted":
                        break
                    time.sleep(0.15)
                self.assertEqual(detail["status"], "accepted", detail)
                self.assertIn("def salvaged", (repo / "app.py").read_text(encoding="utf-8"))

                # P1-4 inspect endpoint data has salvaged=True & persisted stdoutTail!
                insp = store.get_run_inspect(run["taskRef"], card_id="c-salvage")
                self.assertEqual(len(insp["cards"]), 1)
                d0 = insp["cards"][0]["dispatches"][0]
                self.assertTrue(d0["salvaged"])
                self.assertIn("wrote salvaged()", d0["stdoutTail"])

                # Negative guard: timed-out worker with NO verifyCommands and parsed_completed=False MUST NOT salvage!
                def unverified_hang(cli, *, workspace, prompt, **kw):
                    (workspace / "other.py").write_text("UNVERIFIED = 1\n", encoding="utf-8")
                    return WorkerRunOutcome(
                        completed=False, exit_code=1, reason_code="headless_timed_out",
                        parsed_completed=False, elapsed_sec=1200.0, fs_changes=3, stdout_tail="halfway\n",
                    )

                sched._worker_runner = unverified_hang
                run2 = store.create_run(
                    project_id=proj["project_id"], title="NoVerifyHang", base_commit=base,
                    approval_mode="auto",
                    cards=[{
                        "cardId": "c-noverify", "title": "NoVerify", "paths": ["other.py"],
                        "eligibleRoles": ["antigravity"], "maxAttempts": 1, "verifyCommands": [],
                    }],
                )
                sched.wake()
                deadline = time.monotonic() + 15.0
                d2 = None
                while time.monotonic() < deadline:
                    d2 = store.get_run_detail(run2["taskRef"])
                    if d2["poolTerminal"]:
                        break
                    time.sleep(0.15)
                self.assertEqual(d2["status"], "failed", d2)
            finally:
                sched.stop()

    def test_p0_3_role_circuit_breaker_and_fast_crash_attempt_refund(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = tmp_p / "repo"
            base = _init_git_repo(repo)
            data_dir = tmp_p / "data"
            store = TeamUpStore(data_dir / "teamup.sqlite3")
            proj = store.create_project(name="CircuitBreaker", workspace_path=str(repo))
            rt = LocalWorktreeRuntime()
            qb = QuotaAndModelBridge()

            def mixed_worker(cli, *, workspace, prompt, **kw):
                if cli.role == "zcode":
                    return WorkerRunOutcome(
                        completed=False, exit_code=1, reason_code="headless_cli_exit_1",
                        elapsed_sec=8.4, fs_changes=1, stderr_tail="TypeError: fetch failed\n",
                    )
                (workspace / "app.py").write_text("def add(a, b):\n    return a + b\nOK = True\n", encoding="utf-8")
                return WorkerRunOutcome(completed=True, exit_code=0, summary="opencode ok", elapsed_sec=35.0, fs_changes=2)

            fake_clis = {
                "zcode": HostCliInfo(role="zcode", configured=True, exe="zcode.exe", status="ready"),
                "opencode": HostCliInfo(role="opencode", configured=True, exe="oc.exe", status="ready"),
            }
            # Trip after 1 fast crash for test speed? Use production threshold=2 across 2 cards or direct record
            sched = DispatchScheduler(
                store=store, runtime=rt, data_root=data_dir, quota_bridge=qb,
                clis=fake_clis, worker_runner=mixed_worker,
                fast_crash_threshold=2, cooldown_sec=600.0,
            )
            # Force zcode priority first so it claims c1 and crashes in 8.4s -> attempt refunded -> opencode wins!
            sched._role_priority = lambda r: (0 if r == "zcode" else 1, 0)
            sched.start()
            try:
                run = store.create_run(
                    project_id=proj["project_id"], title="CB Test", base_commit=base,
                    approval_mode="auto",
                    cards=[
                        {"cardId": "c1", "title": "C1", "paths": ["app.py"], "eligibleRoles": ["zcode", "opencode"], "maxAttempts": 1},
                        {"cardId": "c2", "title": "C2", "paths": ["other.py"], "eligibleRoles": ["zcode"], "maxAttempts": 1, "dependsOn": ["c1"]},
                    ],
                )
                sched.wake()
                # Wait until c1 passes on opencode (proving zcode's 8.4s crash did NOT burn maxAttempts=1!)
                deadline = time.monotonic() + 20.0
                c1_passed = False
                while time.monotonic() < deadline:
                    det = store.get_run_detail(run["taskRef"])
                    if det["cards"][0]["status"] == "passed":
                        c1_passed = True
                        break
                    time.sleep(0.15)
                self.assertTrue(c1_passed)
                self.assertEqual(det["cards"][0]["assignedRole"], "opencode")
                # Wait until zcode is in cooldown AND c2 stays queued at the same time
                deadline2 = time.monotonic() + 10.0
                det2 = store.get_run_detail(run["taskRef"])
                while time.monotonic() < deadline2:
                    det2 = store.get_run_detail(run["taskRef"])
                    if (
                        sched.clis()["zcode"].status == "cooldown"
                        and det2["cards"][1]["status"] == "queued"
                    ):
                        break
                    time.sleep(0.15)
                self.assertEqual(sched.clis()["zcode"].status, "cooldown")
                self.assertEqual(det2["cards"][1]["status"], "queued")
                zcode_runs_c2 = [r for r in det2["cards"][1]["runs"] if r["role"] == "zcode"]
                self.assertEqual(len(zcode_runs_c2), 1)
                zcode_ids_before = {
                    r["dispatchId"]
                    for c in det2["cards"]
                    for r in c["runs"]
                    if r["role"] == "zcode"
                }
                # Verify c2 stays queued during cooldown and no new zcode dispatch is issued
                time.sleep(0.5)
                det2_after = store.get_run_detail(run["taskRef"])
                self.assertEqual(sched.clis()["zcode"].status, "cooldown")
                self.assertEqual(det2_after["cards"][1]["status"], "queued")
                zcode_ids_after = {
                    r["dispatchId"]
                    for c in det2_after["cards"]
                    for r in c["runs"]
                    if r["role"] == "zcode"
                }
                self.assertEqual(zcode_ids_after, zcode_ids_before)
                self.assertEqual(len(zcode_ids_after), 2)
            finally:
                sched.stop()


if __name__ == "__main__":
    unittest.main()
