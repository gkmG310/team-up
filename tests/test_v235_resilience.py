"""V2.3.5 resilience tests: DSH ACL fail-fast, card verifyCommands, Antigravity idle-wait stall,
structured dry-run details, DSH effort alignment, and single-card retry-card reroute."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import unittest
from unittest import mock

import pytest

from trisession import dispatch_pool, dispatch_spec, headless_job, model_probe, verify_hooks
from trisession.core import utcnow


def _pool_approved(cards=None):
    base = {
        "title": "Batch V235",
        "goal": "Test resilience",
        "scope": "Test resilience scope",
        "leadRole": "codex",
        "baseCommit": "a" * 40,
        "cards": cards or [
            {
                "cardId": "card-a",
                "title": "Card A",
                "summary": "Implement A",
                "paths": ["src/a.py"],
                "eligibleRoles": ["dsh", "kimicode", "opencode"],
                "maxAttempts": 2,
            },
            {
                "cardId": "card-b",
                "title": "Card B",
                "summary": "Implement B",
                "paths": ["src/b.py"],
                "eligibleRoles": ["codex", "kimicode"],
                "maxAttempts": 2,
            },
        ],
        "rescueByLead": True,
        "allowPartialAcceptance": False,
    }
    pool = dispatch_spec.normalize_dispatch_pool(base)
    return {**base, **pool}


def _setup_pool_db(approved):
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE attempts (task_id TEXT, role TEXT, attempt_no TEXT, state TEXT, write_state TEXT, "
        "worktree_json TEXT, native_delivery_json TEXT)"
    )
    conn.execute("BEGIN IMMEDIATE")
    dispatch_pool.initialize(conn, "T-PARENT-1", approved)
    conn.commit()
    return conn


class VerifyCommandsTests(unittest.TestCase):
    def test_normalize_card_verify_commands_accepts_allowlisted(self):
        cmds = verify_hooks.normalize_card_verify_commands([
            "pytest -p no:xonsh backend/tests/test_v060_asr_fallback.py",
            ["python", "scripts/ci_gate1_v060.py", "--strict"],
        ])
        self.assertEqual(
            cmds,
            [
                ["pytest", "-p", "no:xonsh", "backend/tests/test_v060_asr_fallback.py"],
                ["python", "scripts/ci_gate1_v060.py", "--strict"],
            ],
        )

    def test_normalize_card_verify_commands_rejects_shells_and_metachars(self):
        bad_cases = [
            ["pwsh -c echo hi"],
            ["powershell -Command dir"],
            ["cmd /c dir"],
            ["pytest && python evil.py"],
            ["pytest | cat"],
            ["pytest; whoami"],
            ["pytest tests\\test_foo.py"],
            [["pytest", "a&b"]],
            [["pytest", "%COMSPEC%"]],
            [["pytest", "arg\x1b[31m"]],
            [["pytest", "arg\u202eevil"]],
            [["python", "-c", "print(1)"]],
            [["python3", "-uc", "print(1)"]],
            [["node", "-e", "process.exit(0)"]],
            [["node", "--eval=1"]],
            [["git", "-c", "core.fsmonitor=evil", "status"]],
            [["git", "--exec-path=/tmp", "status"]],
            [""],
            [],
            ["python " + "a" * 600],
            ["pytest"] * 9,
            [123],
        ]
        for case in bad_cases:
            with self.subTest(case=case):
                with self.assertRaises(ValueError):
                    verify_hooks.normalize_card_verify_commands(case)

    def test_merge_verify_material_deduplicates_colliding_names(self):
        repo_mat = {
            "configSha256": "d" * 64,
            "minRequired": 1,
            "checks": [
                {"name": "card-verify-1", "command": ["ruff", "check", "."], "timeoutSec": 30.0, "required": True},
            ],
        }
        merged = verify_hooks.merge_verify_material(repo_mat, [["pytest", "-q"]])
        names = [c["name"] for c in merged["checks"]]
        self.assertEqual(names, ["card-verify-1", "card-verify-2"])

    def test_merge_verify_material_and_info_sha_parity(self):
        card_cmds = [["pytest", "-q", "tests/test_a.py"], ["python", "-m", "py_compile", "src/a.py"]]
        # Without repo material
        mat_only = verify_hooks.merge_verify_material(None, card_cmds)
        info_only = verify_hooks.merge_verify_material_info(None, card_cmds)
        self.assertIsNotNone(mat_only)
        self.assertEqual((mat_only["configSha256"], mat_only["minRequired"]), info_only)
        self.assertEqual(len(mat_only["checks"]), 2)
        # With repo material
        repo_sha = "b" * 64
        repo_mat = {
            "configSha256": repo_sha,
            "minRequired": 1,
            "checks": [
                {"name": "lint", "command": ["ruff", "check", "."], "timeoutSec": 30.0, "required": True},
                {"name": "opt", "command": ["python", "--version"], "timeoutSec": 30.0, "required": False},
            ],
        }
        mat_both = verify_hooks.merge_verify_material(repo_mat, card_cmds)
        info_both = verify_hooks.merge_verify_material_info((repo_sha, 1), card_cmds)
        self.assertEqual((mat_both["configSha256"], mat_both["minRequired"]), info_both)
        self.assertEqual(info_both[1], 3)
        self.assertEqual(len(mat_both["checks"]), 4)

    def test_merge_verify_material_enforces_max_checks(self):
        repo_mat = {
            "configSha256": "c" * 64,
            "minRequired": 31,
            "checks": [
                {"name": f"c{i}", "command": ["python", "--version"], "timeoutSec": 10.0, "required": True}
                for i in range(31)
            ],
        }
        with self.assertRaises(verify_hooks.VerifyHookError):
            verify_hooks.merge_verify_material(repo_mat, [["pytest", "-q"], ["python", "-V"]])


class DispatchSpecDetailsTests(unittest.TestCase):
    def test_summary_too_long_returns_structured_details(self):
        long_summary = "x" * 3017
        spec = {
            "cards": [
                {
                    "cardId": "b3-asr-fallback",
                    "title": "ASR Fallback",
                    "summary": long_summary,
                    "paths": ["backend/asr.py"],
                    "eligibleRoles": ["dsh", "codex"],
                }
            ]
        }
        with self.assertRaises(dispatch_spec.DispatchSpecError) as ctx:
            dispatch_spec.normalize_dispatch_pool(spec)
        self.assertEqual(ctx.exception.code, "invalid_cli_card_text")
        self.assertEqual(ctx.exception.details["cardId"], "b3-asr-fallback")
        self.assertEqual(ctx.exception.details["field"], "summary")
        self.assertEqual(ctx.exception.details["length"], 3017)
        self.assertEqual(ctx.exception.details["maxLength"], 3000)

    def test_invalid_verify_commands_returns_allowed_executables(self):
        spec = {
            "cards": [
                {
                    "cardId": "b3-asr-fallback",
                    "title": "ASR Fallback",
                    "summary": "Implement fallback",
                    "paths": ["backend/asr.py"],
                    "eligibleRoles": ["dsh", "codex"],
                    "verifyCommands": ["pwsh -Command pytest"],
                }
            ]
        }
        with self.assertRaises(dispatch_spec.DispatchSpecError) as ctx:
            dispatch_spec.normalize_dispatch_pool(spec)
        self.assertEqual(ctx.exception.code, "invalid_cli_card_verify_commands")
        self.assertEqual(ctx.exception.details["cardId"], "b3-asr-fallback")
        self.assertEqual(ctx.exception.details["field"], "verifyCommands")
        self.assertIn("pytest", ctx.exception.details["allowedExecutables"])

    def test_valid_verify_commands_preserved_on_card(self):
        spec = {
            "cards": [
                {
                    "cardId": "b3-asr-fallback",
                    "title": "ASR Fallback",
                    "summary": "Implement fallback",
                    "paths": ["backend/asr.py"],
                    "eligibleRoles": ["dsh", "codex"],
                    "verifyCommands": ["pytest -p no:xonsh backend/tests/test_v060_asr_fallback.py"],
                }
            ]
        }
        pool = dispatch_spec.normalize_dispatch_pool(spec)
        self.assertEqual(
            pool["cards"][0]["verifyCommands"],
            [["pytest", "-p", "no:xonsh", "backend/tests/test_v060_asr_fallback.py"]],
        )


class HeadlessSandboxAndStallTests(unittest.TestCase):
    def test_dsh_acl_watcher_aborts_on_stderr_and_json_not_plain_stdout(self):
        import scripts.headless_desktop as hd

        abort_plain = threading.Event()
        watcher_plain = hd._live_sandbox_watcher("dsh", abort_plain)
        watcher_plain("stdout", b"Error: sandbox-local: windows-acl workspace grant failed: Win32Error: 5\n")
        watcher_plain("stdout", b"Error: sandbox-local: windows-acl workspace grant failed: Win32Error: 5\n")
        self.assertFalse(abort_plain.is_set())

        abort_stderr = threading.Event()
        watcher_stderr = hd._live_sandbox_watcher("dsh", abort_stderr)
        watcher_stderr("stderr", b"Error: sandbox-local: windows-acl workspace grant failed: Win32Error: 5\n")
        self.assertFalse(abort_stderr.is_set())
        watcher_stderr("stderr", b"Error: sandbox-local: windows-acl workspace grant failed: Win32Error: 5\n")
        self.assertTrue(abort_stderr.is_set())

        abort_json = threading.Event()
        watcher_json = hd._live_sandbox_watcher("dsh", abort_json)
        err_ev = json.dumps({"type": "tool_result", "is_error": True, "content": "sandbox-local: windows-acl workspace grant failed"}).encode() + b"\n"
        watcher_json("stdout", err_ev)
        watcher_json("stdout", err_ev)
        self.assertTrue(abort_json.is_set())

    def test_worker_diagnostic_recognizes_dsh_windows_acl(self):
        import scripts.headless_desktop as hd

        res = headless_job.HeadlessProcessResult(
            "exited", 1, b"", b"Error: sandbox-local: windows-acl workspace grant failed: Win32Error: 5"
        )
        self.assertEqual(hd._worker_diagnostic(res), "sandbox_failed")

    def test_live_progress_tracker_waiting_background_flag(self):
        import scripts.headless_desktop as hd

        # Non-antigravity role must never arm waiting_bg
        codex_tracker = hd._LiveProgressTracker(role="codex")
        codex_tracker.observe_output("stdout", b"root agent idle; waiting for 2 background task(s) to finish\n")
        self.assertFalse(codex_tracker.is_waiting_background())

        tracker = hd._LiveProgressTracker(role="antigravity")
        self.assertFalse(tracker.is_waiting_background())
        tracker.observe_output("stdout", b"root agent idle; waiting for 2 background task(s) to finish\n")
        self.assertTrue(tracker.is_waiting_background())
        # Status-only heartbeat JSON must NOT clear waiting_bg
        tracker.observe_output("stdout", b'{"event":"heartbeat","status":"running"}\n')
        self.assertTrue(tracker.is_waiting_background())
        # Repeated idle line keeps waiting_bg True
        tracker.observe_output("stdout", b"still waiting for background task\n")
        self.assertTrue(tracker.is_waiting_background())
        # Real new activity clears waiting_bg
        tracker.observe_output("stdout", b"Applied edit to backend/asr.py successfully\n")
        self.assertFalse(tracker.is_waiting_background())

    @pytest.mark.skipif(os.name != "nt", reason="Windows Job Object stall check")
    def test_waiting_background_overrides_cpu_grace_stall(self):
        # Spawn a CPU-spinning Python child with zero stdout/FS writes.
        # With stall_timeout=1.5 and is_waiting_background=True, CPU grace is disabled
        # so it must stall at ~1.5s rather than extending to 2.25s.
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            res = headless_job.run_headless_process(
                [sys.executable, "-c", "x = 0\nwhile True:\n    x += 1\n"],
                Path(tmp),
                timeout=10.0,
                stall_timeout=1.5,
                is_waiting_background=lambda: True,
            )
            self.assertEqual(res.status, "stalled")

    def test_run_headless_process_rejects_non_callable_waiting_bg(self):
        with self.assertRaises(ValueError):
            headless_job.run_headless_process(
                [sys.executable, "-c", "pass"],
                Path.cwd(),
                timeout=5.0,
                is_waiting_background="not-callable",
            )


class DshEffortAndBoardDetailsTests(unittest.TestCase):
    def test_probe_dsh_headless_allows_high_and_max_for_deepseek_v4(self):
        fake_settings = {
            "provider": "deepseek-account-platform",
            "model": "deepseek-v4.1-flash",
            "reasoningEffort": "max",
        }
        fake_catalog = {
            "deepseek-account-platform/deepseek-v4.1-flash": {
                "id": "deepseek-account-platform/deepseek-v4.1-flash",
                "model": "deepseek-v4.1-flash",
                "base": "https://api.deepseek.com",
                "keyRef": "env:DSH_KEY",
                "defaultEffort": None,
                "supportedEfforts": [],
            }
        }
        with mock.patch.object(
            model_probe,
            "_read_dsh_profile",
            side_effect=lambda home, profile: (fake_settings, fake_catalog) if profile == "headless" else None,
        ):
            probed = model_probe._probe_dsh_headless(Path.cwd())
        self.assertIsNotNone(probed)
        self.assertEqual(probed["defaultEffort"], "max")
        self.assertEqual(probed["availableModels"][0]["supportedEfforts"], ["high", "max"])

    def test_probe_dsh_headless_allows_high_and_max_for_deepseek_v4_even_without_default_effort(self):
        fake_settings = {
            "provider": "deepseek-account-platform",
            "model": "other-model",
            "reasoningEffort": "",
        }
        fake_catalog = {
            "deepseek-account-platform/other-model": {
                "id": "deepseek-account-platform/other-model",
                "model": "other-model",
                "base": "https://api.deepseek.com",
                "keyRef": "env:DSH_KEY",
                "defaultEffort": None,
                "supportedEfforts": ["low"],
            },
            "deepseek-account-platform/deepseek-v4.1-flash": {
                "id": "deepseek-account-platform/deepseek-v4.1-flash",
                "model": "deepseek-v4.1-flash",
                "base": "https://api.deepseek.com",
                "keyRef": "env:DSH_KEY",
                "defaultEffort": None,
                "supportedEfforts": [],
            },
        }
        with mock.patch.object(
            model_probe,
            "_read_dsh_profile",
            side_effect=lambda home, profile: (fake_settings, fake_catalog) if profile == "headless" else None,
        ):
            probed = model_probe._probe_dsh_headless(Path.cwd())
        self.assertIsNotNone(probed)
        by_id = {m["id"]: m for m in probed["availableModels"]}
        self.assertEqual(by_id["deepseek-account-platform/other-model"]["supportedEfforts"], ["low"])
        self.assertEqual(by_id["deepseek-account-platform/deepseek-v4.1-flash"]["supportedEfforts"], ["high", "max"])

    def test_board_dispatch_details_allows_safe_fields_and_strips_secrets(self):
        import window.kimi_board as kb

        cleaned = kb._dispatch_details({
            "cardId": "b3-asr-fallback",
            "field": "summary",
            "length": 1217,
            "maxLength": 1200,
            "role": "dsh",
            "value": "high",
            "allowed": ["high", "max"],
            "allowedExecutables": ["pytest", "python"],
            "reason": "model_override_required",
            "secret": "sk-live-should-never-appear",
        })
        self.assertEqual(cleaned["cardId"], "b3-asr-fallback")
        self.assertEqual(cleaned["field"], "summary")
        self.assertEqual(cleaned["length"], 1217)
        self.assertEqual(cleaned["maxLength"], 1200)
        self.assertEqual(cleaned["allowed"], ["high", "max"])
        self.assertEqual(cleaned["allowedExecutables"], ["pytest", "python"])
        self.assertNotIn("secret", cleaned)
        # Unsafe string with spaces/newlines or API key in value must be dropped
        bad = kb._dispatch_details({"value": "contains spaces; secret=123"})
        self.assertNotIn("value", bad)
        api_key = kb._dispatch_details({"value": "sk-proj-abcdefghijklmnopqrstuvwxyz123456"})
        self.assertNotIn("value", api_key)

    def test_approval_window_displays_card_verify_commands(self):
        import scripts.approval_window as aw

        card = {
            "requestId": "start-" + "a" * 32,
            "host": "desktop",
            "tool": "propose_task",
            "taskId": "TASK-12345678",
            "attempt": 1,
            "expiresAt": 2000000000,
            "argsSha": "a" * 64,
            "draft": {
                "title": "Batch",
                "scope": "Scope",
                "leadRole": "codex",
                "plan": [{"participant": "codex", "task_role": "lead"}, {"participant": "dsh", "task_role": "worker"}],
                "cards": [
                    {
                        "cardId": "b3-asr",
                        "title": "ASR",
                        "summary": "Do ASR",
                        "paths": ["backend/asr.py"],
                        "eligibleRoles": ["dsh", "kimicode"],
                        "maxAttempts": 2,
                        "verifyCommands": [["pytest", "-p", "no:xonsh", "backend/tests/test_asr.py"]],
                    }
                ],
                "rescueByLead": True,
                "allowPartialAcceptance": False,
            },
        }
        copy = aw._card_kind_and_copy(card, {})
        detail_dict = dict(copy["details"])
        self.assertIn("强验证命令", detail_dict)
        self.assertEqual(detail_dict["强验证命令"], "pytest -p no:xonsh backend/tests/test_asr.py")


class SingleCardRetryPoolTests(unittest.TestCase):
    def test_exclude_role_skips_excluded_and_prevents_emptying_pool(self):
        approved = _pool_approved()
        conn = _setup_pool_db(approved)
        conn.execute("BEGIN IMMEDIATE")
        excluded = dispatch_pool.exclude_role(conn, "T-PARENT-1", approved, "card-a", "dsh")
        self.assertEqual(excluded, ["dsh"])
        # dsh can no longer allocate card-a
        run_dsh = "1" * 64
        self.assertIsNone(dispatch_pool.allocate(conn, "T-PARENT-1", approved, "dsh", run_dsh, online_roles=("dsh", "kimicode")))
        # kimicode picks up card-a immediately
        run_kimi = "2" * 64
        alloc = dispatch_pool.allocate(conn, "T-PARENT-1", approved, "kimicode", run_kimi, online_roles=("dsh", "kimicode"))
        self.assertIsNotNone(alloc)
        self.assertEqual(alloc["cardId"], "card-a")
        # Excluding remaining roles until empty must fail
        dispatch_pool.exclude_role(conn, "T-PARENT-1", approved, "card-a", "kimicode")
        with self.assertRaisesRegex(ValueError, "pool_no_remaining_eligible_role"):
            dispatch_pool.exclude_role(conn, "T-PARENT-1", approved, "card-a", "opencode")
        conn.commit()

    def test_manual_card_retry_requeues_and_caps_refunds(self):
        approved = _pool_approved()
        conn = _setup_pool_db(approved)
        # Simulate 3 manual card retries on card-a; each refunds attempt and requeues card-a
        for i in range(1, 4):
            run_key = f"{i:064x}"
            exec_id = f"T-20261207-00000{i}-{i:06x}"
            conn.execute("BEGIN IMMEDIATE")
            alloc = dispatch_pool.allocate(conn, "T-PARENT-1", approved, "dsh", run_key, online_roles=("dsh",))
            self.assertEqual(alloc["cardId"], "card-a")
            self.assertEqual(alloc["attempt"], 1)
            dispatch_pool.bind_execution(conn, "T-PARENT-1", approved, "dsh", run_key, exec_id)
            conn.execute(
                "INSERT INTO attempts VALUES (?,?,?,?,?,?,?)",
                (
                    exec_id, "dsh", "1", "stopped", "stopped", "{}",
                    json.dumps({"run": run_key, "state": "failed", "diagnostic": {"reasonCode": "pool_card_retry_requested"}}),
                ),
            )
            state = dispatch_pool.record_outcome(
                conn, "T-PARENT-1", approved, "dsh", run_key,
                verified_sealed=True, reason="pool_card_retry_requested",
            )
            conn.commit()
            self.assertEqual(state, "queued")
        # 4th manual retry exceeds _MAX_MANUAL_RETRIES (3) -> fails exhausted without refund (no bijection break)
        run4 = f"{4:064x}"
        exec4 = "T-20261207-000004-000004"
        conn.execute("BEGIN IMMEDIATE")
        alloc4 = dispatch_pool.allocate(conn, "T-PARENT-1", approved, "dsh", run4, online_roles=("dsh",))
        self.assertEqual(alloc4["attempt"], 1)
        dispatch_pool.bind_execution(conn, "T-PARENT-1", approved, "dsh", run4, exec4)
        conn.execute(
            "INSERT INTO attempts VALUES (?,?,?,?,?,?,?)",
            (
                exec4, "dsh", "1", "stopped", "stopped", "{}",
                json.dumps({"run": run4, "state": "failed", "diagnostic": {"reasonCode": "pool_card_retry_requested"}}),
            ),
        )
        state4 = dispatch_pool.record_outcome(
            conn, "T-PARENT-1", approved, "dsh", run4,
            verified_sealed=True, reason="pool_card_retry_requested",
        )
        conn.commit()
        self.assertEqual(state4, "failed_exhausted")

    def test_final_material_succeeds_after_manual_card_retry_and_reroute(self):
        approved = _pool_approved(cards=[
            {
                "cardId": "card-a",
                "title": "Card A",
                "summary": "Implement A",
                "paths": ["src/a.py"],
                "eligibleRoles": ["dsh", "kimicode"],
                "maxAttempts": 2,
            },
        ])
        conn = _setup_pool_db(approved)
        conn.execute(
            "CREATE TABLE branches (task_id TEXT, role TEXT, current_attempt TEXT, status TEXT, review_state TEXT, handback_state TEXT)"
        )
        conn.execute(
            "CREATE TABLE receipts (receipt_id TEXT, task_id TEXT, role TEXT, attempt_no TEXT, source TEXT, kind TEXT, "
            "state TEXT, handback_id TEXT, artifacts_json TEXT, content_sha256 TEXT)"
        )
        # Round 1: dsh allocated, then stopped via manual retry-card
        run1 = "a" * 64
        exec1 = "T-20261207-000011-aaaaaa"
        conn.execute("BEGIN IMMEDIATE")
        dispatch_pool.allocate(conn, "T-PARENT-1", approved, "dsh", run1, online_roles=("dsh", "kimicode"))
        dispatch_pool.bind_execution(conn, "T-PARENT-1", approved, "dsh", run1, exec1)
        conn.execute(
            "INSERT INTO attempts VALUES (?,?,?,?,?,?,?)",
            (
                exec1, "dsh", "1", "stopped", "stopped", "{}",
                json.dumps({"run": run1, "state": "failed", "diagnostic": {"reasonCode": "pool_card_retry_requested"}}),
            ),
        )
        st1 = dispatch_pool.record_outcome(
            conn, "T-PARENT-1", approved, "dsh", run1, verified_sealed=True, reason="pool_card_retry_requested"
        )
        dispatch_pool.exclude_role(conn, "T-PARENT-1", approved, "card-a", "dsh")
        conn.commit()
        self.assertEqual(st1, "queued")

        # Round 2: kimicode picks up card-a and passes handback cleanly
        run2 = "b" * 64
        exec2 = "T-20261207-000012-bbbbbb"
        commit_sha = "c" * 40
        hb_id = "R-" + "1" * 16
        rv_id = "R-" + "2" * 16
        conn.execute("BEGIN IMMEDIATE")
        alloc2 = dispatch_pool.allocate(conn, "T-PARENT-1", approved, "kimicode", run2, online_roles=("dsh", "kimicode"))
        self.assertEqual(alloc2["cardId"], "card-a")
        dispatch_pool.bind_execution(conn, "T-PARENT-1", approved, "kimicode", run2, exec2)
        conn.execute(
            "INSERT INTO attempts VALUES (?,?,?,?,?,?,?)",
            (
                exec2, "kimicode", "1", "handed_back", "stopped",
                json.dumps({"commit": commit_sha, "base": approved["baseCommit"], "execution_origin": "headless_cli"}),
                json.dumps({"run": run2, "state": "finished"}),
            ),
        )
        conn.execute(
            "INSERT INTO branches VALUES (?,?,?,?,?,?)",
            (exec2, "kimicode", "1", "reviewed", "accepted", "final"),
        )
        conn.execute(
            "INSERT INTO receipts VALUES (?,?,?,?,?,?,?,?,?,?)",
            (hb_id, exec2, "kimicode", "1", "real", "handback", "accepted", None,
             json.dumps([{"sha256": "d" * 64}]), "e" * 64),
        )
        conn.execute(
            "INSERT INTO receipts VALUES (?,?,?,?,?,?,?,?,?,?)",
            (rv_id, exec2, "kimicode", "1", "real", "review", "accepted", hb_id, "[]", "f" * 64),
        )
        st2 = dispatch_pool.record_outcome(
            conn, "T-PARENT-1", approved, "kimicode", run2,
            verified_sealed=True, commit=commit_sha, receipt_id=hb_id,
        )
        conn.commit()
        self.assertEqual(st2, "passed")

        # Verify final_material validates cleanly without pool_run_history_changed!
        conn.execute("BEGIN")
        material = dispatch_pool.final_material(conn, "T-PARENT-1", approved)
        conn.commit()
        self.assertEqual(len(material["cards"]), 1)
        self.assertEqual(material["cards"][0]["state"], "passed")
        self.assertEqual(material["cards"][0]["role"], "kimicode")
        self.assertEqual(material["cards"][0]["commit"], commit_sha)

    def test_exclude_role_rejects_non_eligible_and_keeps_projection_consistent(self):
        approved = _pool_approved()
        conn = _setup_pool_db(approved)
        conn.execute("BEGIN IMMEDIATE")
        # codex is lead but NOT in card-a's eligibleRoles -> rejected
        with self.assertRaisesRegex(ValueError, "pool_bad_exclude_role"):
            dispatch_pool.exclude_role(conn, "T-PARENT-1", approved, "card-a", "codex")
        # Excluding codex on card-b (where codex IS eligible) also keeps projection terminal=True when failed_exhausted
        dispatch_pool.exclude_role(conn, "T-PARENT-1", approved, "card-b", "codex")
        conn.execute("UPDATE dispatch_pool_cards SET state='passed', attempt=1 WHERE card_id='card-a'")
        conn.execute("UPDATE dispatch_pool_cards SET state='failed_exhausted', role='kimicode', attempt=2 WHERE card_id='card-b'")
        proj = dispatch_pool.projection(conn, "T-PARENT-1", approved)
        conn.commit()
        self.assertTrue(proj["terminal"])

    def test_cli_retry_card_parser_and_args(self):
        import scripts.teamup_cli as cli

        parser = cli.parser()
        ns = parser.parse_args([
            "task", "retry-card",
            "--task", "TASK-6952C3B4",
            "--card", "b3-asr-fallback",
            "--exclude-role", "dsh",
            "--reason", "dsh acl broken",
            "--timeout", "10",
        ])
        self.assertEqual(ns.command, "task")
        self.assertEqual(ns.action, "retry-card")
        self.assertEqual(ns.task, "TASK-6952C3B4")
        self.assertEqual(ns.card, "b3-asr-fallback")
        self.assertEqual(ns.exclude_role, "dsh")
        self.assertEqual(ns.timeout, 10)

    def test_seal_shared_worktrees_skips_antigravity_and_codex_summary_only(self):
        import tempfile
        from contextlib import closing
        import scripts.six_host_shared_pilot as shp
        from trisession.core import canonical, digest

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            root = data / "TeamUpR9SixTest-01234567"
            state = root / "six-test-01234567"
            attempts = root / "attempts"
            (state / "real").mkdir(parents=True)
            (state / "codex-summary").mkdir(parents=True)
            (attempts / "A").mkdir(parents=True)
            policy = {
                "deployment_id": "DEP-SIX-TEST-01234567",
                "ledger_instance_id": "LEDGER-SIX-TEST-01234567",
                "state_root": str(state),
                "service_sid": "S-1-5-21-1000-1000-1000-1002",
                "dsh_medium_client_sid": "S-1-5-21-1000-1000-1000-1001",
                "service_sid_mode": "token_user",
                "shared_ledger_test": True,
                "coordinator_pipe": r"\\.\pipe\teamup-r9-six-01234567",
                "pipe_io_timeout_sec": 5,
                "attempt_worktree": {"worktree_parent": str(attempts)},
            }
            ledger = state / "real" / "hub.sqlite3"
            summary = str(state / "codex-summary")
            wt_a = str(attempts / "A")
            ag_card = {
                "requestId": "start-" + "1" * 32,
                "deploymentId": policy["deployment_id"],
                "ledgerId": policy["ledger_instance_id"],
                "draft": {
                    "leadRole": "antigravity",
                    "cards": [{"cardId": "c1", "eligibleRoles": ["dsh"]}],
                    "executionModes": {"dsh": "cli"},
                },
            }
            codex_card = {
                "requestId": "start-" + "2" * 32,
                "deploymentId": policy["deployment_id"],
                "ledgerId": policy["ledger_instance_id"],
                "draft": {
                    "leadRole": "codex",
                    "cards": [{"cardId": "c1", "eligibleRoles": ["dsh"]}],
                    "executionModes": {"dsh": "cli"},
                },
            }
            with closing(sqlite3.connect(ledger)) as db:
                db.execute("CREATE TABLE ledger_meta(id INTEGER, deployment_id TEXT, ledger_instance_id TEXT)")
                db.execute("INSERT INTO ledger_meta VALUES(1,?,?)", (policy["deployment_id"], policy["ledger_instance_id"]))
                db.execute(
                    "CREATE TABLE shared_task_drafts(request_id TEXT, state TEXT, task_id TEXT, card_json TEXT, args_sha TEXT)"
                )
                db.execute(
                    "CREATE TABLE task_preauthorizations(request_id TEXT, task_id TEXT, revoked INTEGER, displayed_digest TEXT)"
                )
                for tid, card_obj in (("T-pool-1", ag_card), ("T-pool-2", codex_card)):
                    args_sha = digest(card_obj["draft"])
                    card_obj["argsSha"] = args_sha
                    disp = digest({k: v for k, v in card_obj.items() if k != "displayedDigest"})
                    card_obj["displayedDigest"] = disp
                    raw_c = canonical(card_obj)
                    db.execute("INSERT INTO shared_task_drafts VALUES(?,?,?,?,?)", (card_obj["requestId"], "committed", tid, raw_c, args_sha))
                    db.execute("INSERT INTO task_preauthorizations VALUES(?,?,0,?)", (card_obj["requestId"], tid, disp))
                db.execute(
                    "CREATE TABLE receipts(task_id TEXT, role TEXT, attempt_no TEXT, kind TEXT, state TEXT, source TEXT, artifacts_json TEXT)"
                )
                db.execute("CREATE TABLE events(type TEXT, task_id TEXT, role TEXT, actor TEXT)")
                db.execute("CREATE TABLE shared_pilot_steps(step_id TEXT, task_id TEXT, action TEXT, state TEXT)")
                db.execute(
                    "CREATE TABLE attempts(task_id TEXT,role TEXT,attempt_no TEXT,state TEXT,write_state TEXT,"
                    "target_workspace TEXT,target_workspace_real TEXT,target_workspace_dev TEXT,"
                    "target_workspace_ino TEXT,worktree_json TEXT,native_delivery_json TEXT,detail TEXT,delivery_id TEXT)"
                )
                # Real legacy ledger shape: handed_back overwrites detail='交回：final', proved via coordinator_summary receipt + event/step
                ag_art = json.dumps([{"name": "coordinator_summary", "path": str(Path(summary) / "T-pool-1-step.json"), "sha256": "a" * 64}])
                codex_art = json.dumps([{"name": "coordinator_summary", "path": str(Path(summary) / "T-pool-2-step.json"), "sha256": "b" * 64}])
                db.execute(
                    "INSERT INTO receipts VALUES(?,?,?,?,?,?,?)",
                    ("T-pool-1", "antigravity", "1", "handback", "accepted", "real", ag_art),
                )
                db.execute("INSERT INTO events VALUES('handback.received','T-pool-1','antigravity','coordinator')")
                db.execute(
                    "INSERT INTO receipts VALUES(?,?,?,?,?,?,?)",
                    ("T-pool-2", "codex", "1", "handback", "accepted", "real", codex_art),
                )
                db.execute("INSERT INTO shared_pilot_steps VALUES('step-2','T-pool-2','codex_handback','committed')")
                db.execute(
                    "INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("T-pool-1", "antigravity", "1", "handed_back", "not_delivered", summary, summary, "42", "9", "{}", "", "交回：final", ""),
                )
                db.execute(
                    "INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("T-pool-2", "codex", "1", "handed_back", "not_delivered", summary, summary, "42", "9", "", "", "交回：final", ""),
                )
                db.execute(
                    "INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("T-leaf-1", "dsh", "1", "handed_back", "stopped", wt_a, wt_a, "42", "1", '{"branch":"b"}', "", "", "DEL-1"),
                )
                db.commit()

            class FakeAcl:
                def __init__(self, *args):
                    pass
                def seal(self, path, *, require_no_write_handles, expected_root):
                    pass
                def _check_no_writers(self, path, *, expected_root):
                    pass
                def verify(self, path, *, writable, expected_root):
                    if writable:
                        raise AssertionError("writable")

            def identity(path):
                p = Path(path)
                return {
                    "ok": True,
                    "hasReparseAncestor": False,
                    "realPath": str(p),
                    "device": 42,
                    "inode": 9 if p.name == "codex-summary" else 1,
                }

            with mock.patch.object(shp, "_PROGRAM_DATA", data), \
                 mock.patch("trisession.admin_auth.verify_protected_path", return_value=True), \
                 mock.patch("trisession.admin_auth.directory_physical_identity", side_effect=identity), \
                 mock.patch("trisession.worktree_acl.WindowsWorktreeAcl", FakeAcl):
                res = shp._seal_shared_worktrees_after_stopped(policy)
                self.assertTrue(res["writeAccessRevoked"])
                self.assertEqual([w["role"] for w in res["worktrees"]], ["dsh"])

                # Unhanded-back summary attempt (state='delivered', detail='coordinator_aggregate') also passes
                with closing(sqlite3.connect(ledger)) as db:
                    db.execute("UPDATE attempts SET state='delivered', detail='coordinator_aggregate' WHERE task_id='T-pool-1'")
                    db.commit()
                self.assertTrue(shp._seal_shared_worktrees_after_stopped(policy)["writeAccessRevoked"])
                with closing(sqlite3.connect(ledger)) as db:
                    db.execute("UPDATE attempts SET state='handed_back', detail='交回：final' WHERE task_id='T-pool-1'")
                    db.commit()

                # Failure case 1: handed_back without coordinator provenance (no event and no committed step) MUST fail closed
                with closing(sqlite3.connect(ledger)) as db:
                    db.execute("DELETE FROM events WHERE task_id='T-pool-1'")
                    db.commit()
                self.assertFalse(shp._seal_shared_worktrees_after_stopped(policy)["writeAccessRevoked"])
                with closing(sqlite3.connect(ledger)) as db:
                    db.execute("INSERT INTO events VALUES('handback.received','T-pool-1','antigravity','coordinator')")
                    db.commit()

                # Failure case 2: handed_back without coordinator_summary artifact MUST fail closed
                with closing(sqlite3.connect(ledger)) as db:
                    db.execute("UPDATE receipts SET artifacts_json='[]' WHERE task_id='T-pool-1' AND kind='handback'")
                    db.commit()
                self.assertFalse(shp._seal_shared_worktrees_after_stopped(policy)["writeAccessRevoked"])
                with closing(sqlite3.connect(ledger)) as db:
                    db.execute("UPDATE receipts SET artifacts_json=? WHERE task_id='T-pool-1' AND kind='handback'", (ag_art,))
                    db.commit()

                # Failure case 3: write_state='writing' MUST fail closed
                with closing(sqlite3.connect(ledger)) as db:
                    db.execute("UPDATE attempts SET write_state='writing' WHERE task_id='T-pool-1'")
                    db.commit()
                self.assertFalse(shp._seal_shared_worktrees_after_stopped(policy)["writeAccessRevoked"])

                # Failure case 4: drifted frozen inode MUST fail closed
                with closing(sqlite3.connect(ledger)) as db:
                    db.execute("UPDATE attempts SET write_state='not_delivered', target_workspace_ino='999' WHERE task_id='T-pool-1'")
                    db.commit()
                self.assertFalse(shp._seal_shared_worktrees_after_stopped(policy)["writeAccessRevoked"])

                # Failure case 5: worker claim receipt present MUST fail closed
                with closing(sqlite3.connect(ledger)) as db:
                    db.execute("UPDATE attempts SET target_workspace_ino='9' WHERE task_id='T-pool-1'")
                    db.execute("INSERT INTO receipts VALUES('T-pool-1','antigravity','1','claim','accepted','real','[]')")
                    db.commit()
                self.assertFalse(shp._seal_shared_worktrees_after_stopped(policy)["writeAccessRevoked"])

                # Failure case 6: unapproved leadRole mismatch (antigravity on codex-led task) MUST fail closed
                with closing(sqlite3.connect(ledger)) as db:
                    db.execute("DELETE FROM receipts WHERE kind='claim'")
                    db.execute(
                        "INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        ("T-pool-2", "antigravity", "1", "handed_back", "not_delivered", summary, summary, "42", "9", "{}", "", "交回：final", ""),
                    )
                    db.commit()
                self.assertFalse(shp._seal_shared_worktrees_after_stopped(policy)["writeAccessRevoked"])

    @pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5.1 Task Scheduler check")
    def test_teamup_ops_desktop_principal_sid_xml_and_com_resolution(self):
        import subprocess

        ops_path = Path(__file__).resolve().parents[1] / "scripts" / "TeamUpOps.ps1"
        script = f"""
$astErrors = $null; $tokens = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{ops_path}', [ref]$tokens, [ref]$astErrors)
if ($astErrors.Count -gt 0) {{ exit 11 }}
$fn = $ast.FindAll({{ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Test-TeamUpDesktopPrincipalSid' }}, $true) | Select-Object -First 1
if ($null -eq $fn) {{ exit 12 }}
Invoke-Expression $fn.Extent.Text
$me = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$sid = $me.User.Value
$shortAcct = ($me.Name -split '\\\\')[-1]
$xmlOk = '<?xml version="1.0" encoding="UTF-16"?><Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task"><Principals><Principal id="Author"><UserId>' + $sid + '</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals></Task>'
$xmlOmittedRl = '<?xml version="1.0" encoding="UTF-16"?><Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task"><Principals><Principal id="Author"><UserId>' + $sid + '</UserId><LogonType>InteractiveToken</LogonType></Principal></Principals></Task>'
$xmlHigh = $xmlOk -replace 'LeastPrivilege','HighestAvailable'
$tSid = [pscustomobject]@{{ Xml=$xmlOk; Definition=[pscustomobject]@{{ Principal=[pscustomobject]@{{ UserId=$sid; RunLevel=0; LogonType=3 }} }} }}
$tAcct = [pscustomobject]@{{ Xml=$xmlOk; Definition=[pscustomobject]@{{ Principal=[pscustomobject]@{{ UserId=$shortAcct; RunLevel=0; LogonType=3 }} }} }}
$tOmitOk = [pscustomobject]@{{ Xml=$xmlOmittedRl; Definition=[pscustomobject]@{{ Principal=[pscustomobject]@{{ UserId=$shortAcct; RunLevel=0; LogonType=3 }} }} }}
$tOmitHighCom = [pscustomobject]@{{ Xml=$xmlOmittedRl; Definition=[pscustomobject]@{{ Principal=[pscustomobject]@{{ UserId=$shortAcct; RunLevel=1; LogonType=3 }} }} }}
$tBadXml = [pscustomobject]@{{ Xml=$xmlHigh; Definition=[pscustomobject]@{{ Principal=[pscustomobject]@{{ UserId=$shortAcct; RunLevel=0; LogonType=3 }} }} }}
$tBadCom = [pscustomobject]@{{ Xml=$xmlOk; Definition=[pscustomobject]@{{ Principal=[pscustomobject]@{{ UserId='Guest'; RunLevel=0; LogonType=3 }} }} }}
$tDtd = [pscustomobject]@{{ Xml='<!DOCTYPE x><Task/>'; Definition=[pscustomobject]@{{ Principal=[pscustomobject]@{{ UserId=$sid; RunLevel=0; LogonType=3 }} }} }}
if (-not (Test-TeamUpDesktopPrincipalSid -Task $tSid -ExpectedSid $sid)) {{ exit 21 }}
if (-not (Test-TeamUpDesktopPrincipalSid -Task $tAcct -ExpectedSid $sid)) {{ exit 22 }}
if (-not (Test-TeamUpDesktopPrincipalSid -Task $tOmitOk -ExpectedSid $sid)) {{ exit 26 }}
if (Test-TeamUpDesktopPrincipalSid -Task $tOmitHighCom -ExpectedSid $sid) {{ exit 27 }}
if (Test-TeamUpDesktopPrincipalSid -Task $tBadXml -ExpectedSid $sid) {{ exit 23 }}
if (Test-TeamUpDesktopPrincipalSid -Task $tBadCom -ExpectedSid $sid) {{ exit 24 }}
if (Test-TeamUpDesktopPrincipalSid -Task $tDtd -ExpectedSid $sid) {{ exit 25 }}
exit 0
"""
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")
