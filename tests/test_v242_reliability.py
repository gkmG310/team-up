"""Isolation and boundary regressions for the V2.4.2 reliability changes."""
from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from trisession import attempt_worktree, dispatch_spec, kimi_renewal, readable_diff, verify_hooks
from trisession.readonly_mounts import MountError, attach_junction, detach_junction, freeze_mounts, verify_junction


def git(root, *args):
    return subprocess.check_output([attempt_worktree._git_binary(), "-C", str(root), *args],
                                   stderr=subprocess.PIPE, text=True).strip()


def seed(root):
    git(root, "init", "-q")
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
    (root / "src" / "removed.py").write_text("old = True\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    return git(root, "rev-parse", "HEAD")


class ReliabilityV242Tests(unittest.TestCase):
    def test_failure_tail_retains_specific_line_and_redacts_absolute_paths(self):
        root = Path(r"C:\Private Workspace\attempt")
        message = (
            "discarded noise\n" * 200
            + r"FAILED C:\Private Workspace\attempt\case\test_import.py:57: AssertionError: expected 3"
            + "\n"
            + r"ERROR C:\other\hidden.py:11: check failed, preserve the rest of this line"
        )
        safe = verify_hooks._safe_failure_text(message, worktree_root=root)
        self.assertIn(r"<repo>/case\test_import.py:57: AssertionError", safe)
        self.assertNotIn("hidden.py", safe)
        saved = verify_hooks.verify_failure_from_checks(
            {"checks": [{"name": "unit", "required": True, "ok": False, "exitCode": 1,
                         "outputPreview": message}]}, worktree_root=root,
        )
        self.assertIn(r"FAILED <repo>/case\test_import.py:57: AssertionError", saved["outputPreview"])
        self.assertIn(":11: check failed, preserve the rest", saved["outputPreview"])
        self.assertNotIn("discarded noise", saved["outputPreview"])
        self.assertTrue(verify_hooks.valid_verify_failure(saved))

    def test_pytest_summary_and_short_traceback_preserve_specific_failure(self):
        root = Path(r"C:\Private Workspace\attempt")
        traceback = (
            "Traceback (most recent call last):\n"
            '  File "C:\\Private Workspace\\attempt\\test_marker.py", line 57, in test_marker\n'
            "    raise AssertionError('marker missing')\n"
            "AssertionError: marker missing"
        )
        safe = verify_hooks._safe_failure_text(traceback, worktree_root=root)
        self.assertEqual(verify_hooks._failure_excerpt(safe), safe)
        self.assertIn('<repo>/test_marker.py", line 57', safe)
        long_pytest = "noise\n" * 400 + (
            "=========================== short test summary info ===========================\n"
            "FAILED C:\\Private Workspace\\attempt\\test_marker.py::test_marker - AssertionError: marker missing\n"
            "============================== 1 failed in 0.12s ==============================="
        )
        preview = verify_hooks._failure_excerpt(verify_hooks._safe_failure_text(long_pytest, worktree_root=root))
        self.assertTrue(preview.startswith("===="), preview)
        self.assertIn("short test summary info", preview)
        self.assertIn("FAILED <repo>/test_marker.py::test_marker - AssertionError", preview)
        self.assertIn("1 failed in 0.12s", preview)
        self.assertNotIn("noise", preview)
        quiet = "discarded log line\n" * 100 + "FAILED test_a.py::test_a\nFAILED test_b.py::test_b\n2 failed\n"
        self.assertEqual(verify_hooks._failure_excerpt(quiet), quiet[quiet.index("FAILED"):].strip())
        chained = "trace noise\n" * 140 + traceback + "\nThe above exception was the direct cause:\n" + traceback
        self.assertEqual(verify_hooks._failure_excerpt(chained).count("Traceback (most recent call last):"), 2)

    def test_legacy_bare_config_migration_refuses_live_checkout_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t).resolve()
            bare = root / "staging.git"
            git(root, "init", "--bare", str(bare))
            self.assertFalse(attempt_worktree.worktree_config_enabled(bare))
            config = bare / "config"
            previous = config.read_bytes()
            (bare / "worktrees" / "active").mkdir(parents=True)
            with self.assertRaisesRegex(ValueError, "readonly_mount_staging_in_use"):
                attempt_worktree.enable_worktree_config(bare)
            self.assertEqual(config.read_bytes(), previous)
            (bare / "worktrees" / "active").rmdir()
            (bare / "config.worktree").write_text("[core]\n\tbare = true\n", encoding="utf-8")
            attempt_worktree.enable_worktree_config(bare)
            self.assertTrue(attempt_worktree.worktree_config_enabled(bare))
            migrated = config.read_bytes()
            attempt_worktree.enable_worktree_config(bare)
            self.assertEqual(config.read_bytes(), migrated)
            self.assertEqual(git(bare, "rev-parse", "--is-bare-repository"), "true")

    def test_historical_git_checkout_allows_migration_after_ledger_write_closeout(self):
        from types import SimpleNamespace
        from trisession.core import Service

        with tempfile.TemporaryDirectory() as t:
            parent = Path(t).resolve()
            upstream = parent / "upstream"
            upstream.mkdir()
            base = seed(upstream)
            repo, checkout = parent / "staging.git", parent / "historical-checkout"
            git(parent, "clone", "--bare", str(upstream), str(repo))
            git(repo, "config", "--remove-section", "remote.origin")
            attempt_worktree.create_worktree(repo, checkout, "teamup/historic/codex/a1", base)
            row = {"target_workspace": str(checkout), "worktree_json": json.dumps({"staging_repo": str(repo)}),
                   "state": "claimed", "write_state": "writing"}
            service = SimpleNamespace(store=SimpleNamespace(rows=lambda _: [row]),
                                      _assert_frozen_workspace_identity=lambda _, path: self.assertEqual(Path(path), checkout))
            self.assertFalse(Service._staging_worktrees_sealed(service, repo))
            row.update(state="handed_back", write_state="stopped")
            self.assertTrue(Service._staging_worktrees_sealed(service, repo))
            attempt_worktree.enable_worktree_config(repo, linked_worktrees_sealed=True)
            self.assertEqual(git(checkout, "rev-parse", "HEAD"), base)
            self.assertEqual(git(checkout, "status", "--porcelain"), "")

    @unittest.skipUnless(os.name == "nt", "requires the Windows Job implementation")
    def test_output_heartbeat_does_not_reset_zero_file_progress_deadline(self):
        from trisession.headless_job import run_headless_process

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            cmd = [sys.executable, "-I", "-B", "-c",
                   "import time\nfor _ in range(50):\n print('heartbeat', flush=True)\n time.sleep(.04)"]
            result = run_headless_process(cmd, root, timeout=3, stall_timeout=2,
                                          no_fs_change_timeout=.5, on_output=lambda *_: None)
            self.assertEqual(result.status, "zero_progress_stalled")
            self.assertIn(b"heartbeat", result.stdout)
            result = run_headless_process(cmd, root, timeout=.3, stall_timeout=2, no_fs_change_timeout=1)
            self.assertEqual(result.status, "timeout")

    def test_warm_worktree_has_same_base_and_unstaged_add_modify_delete(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve()
            upstream = root / "repo"
            upstream.mkdir()
            base = seed(upstream)
            bare = root / "staging.git"
            git(root, "clone", "--bare", str(upstream), str(bare))
            git(bare, "config", "--remove-section", "remote.origin")
            attempt_worktree.enable_worktree_config(bare)
            first, second = root / "attempt1", root / "attempt2"
            one, two = "teamup/fixture/codex/a1", "teamup/fixture/opencode/a1"
            attempt_worktree.create_worktree(bare, first, one, base)
            attempt_worktree.create_worktree(bare, second, two, base)
            attempt_worktree.install_mount_excludes(bare, first, one, base, ["src/node_modules"])
            self.assertEqual(git(first, "status", "--porcelain"), "")
            self.assertEqual(git(second, "status", "--porcelain"), "")
            if os.name == "nt":
                mirror = root / "mount-fixture"
                mirror.mkdir()
                (mirror / "readme.txt").write_text("dependency")
                junction = first / "src" / "node_modules"
                attach_junction(junction, mirror)
                try:
                    self.assertEqual(git(first, "status", "--porcelain"), "")
                finally:
                    detach_junction(junction, mirror)
            (first / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            (first / "src" / "removed.py").unlink()
            (first / "src" / "created.py").write_text("new = True\n", encoding="utf-8")
            (first / "outside.py").write_text("forbidden = True\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "approved write scope"):
                attempt_worktree.snapshot_warm_worktree(bare, first, one, base, ["src"], "a" * 64)
            (first / "outside.py").unlink()
            commit = attempt_worktree.snapshot_warm_worktree(bare, first, one, base, ["src"], "a" * 64)
            self.assertTrue(attempt_worktree.apply_warm_worktree(bare, second, two, base, ["src"], commit))
            self.assertEqual(git(second, "rev-parse", "HEAD"), base)
            self.assertEqual(git(second, "diff", "--cached", "--name-only"), "")
            self.assertEqual((second / "src" / "created.py").read_text(), "new = True\n")
            self.assertFalse((second / "src" / "removed.py").exists())
            self.assertEqual((second / "src" / "app.py").read_text(), "VALUE = 1\n")
            from trisession.pool_runtime import _checkout_unchanged

            class Service:
                def _worktree_validate(self, attempt, *, at_base):
                    return {"staging_repo": str(bare), "branch": two, "base": base}
            warm_attempt = {"native_delivery_json": json.dumps({"source": "headless_cli_job", "warmInputCommit": commit})}
            self.assertTrue(_checkout_unchanged(Service(), warm_attempt, second))
            self.assertFalse(_checkout_unchanged(Service(), {}, second))
            (second / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            self.assertFalse(_checkout_unchanged(Service(), warm_attempt, second))
            final = attempt_worktree.pin_worktree(bare, second, two, base)
            self.assertEqual(git(second, "rev-list", "--max-count=1", "--parents", final).split(), [final, base])

    def test_large_diff_keeps_hunks_exact_counts_and_verified_single_file_selector(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            base = seed(root)
            def pattern(prefix):
                return "".join(f"{prefix}_{i} = '{'x' * 38}'\n" for i in range(2100))
            (root / "src" / "app.py").write_text(pattern("edit"), encoding="utf-8", newline="\n")
            (root / "other.py").write_text(pattern("new"), encoding="utf-8", newline="\n")
            git(root, "add", ".")
            git(root, "commit", "-qm", "large")
            commit = git(root, "rev-parse", "HEAD")
            files, _ = readable_diff.project_readable_diff(root, base, commit, file="src/app.py")
            self.assertEqual(len(files), 1)
            self.assertEqual((files[0]["additions"], files[0]["deletions"]), (2100, 1))
            self.assertIn("@@", files[0]["unified"])
            self.assertIn("+edit_0", files[0]["unified"])
            with self.assertRaisesRegex(FileNotFoundError, "diff_file_not_found"):
                readable_diff.project_readable_diff(root, base, commit, file="missing.py")
            with self.assertRaises(ValueError):
                readable_diff.project_readable_diff(root, base, commit, file="../outside.py")
            cli = importlib.import_module("scripts.teamup_cli")
            args = cli.parser().parse_args(["diff", "--task", "TASK-AABBCCDD", "--role", "opencode",
                                           "--file", "src/app.py", "--text"])
            class Board:
                def call(inner, route, *, query):
                    self.assertEqual(query["file"], "src/app.py")
                    return {"ok": True, "files": files}
            self.assertTrue(cli.run(args, Board())["text"].startswith("--stat\nmodified src/app.py (+2100/-1)"))

    def test_card_fields_and_same_python_import_order_at_both_privilege_levels(self):
        card = {"cardId": "python-1", "title": "Check", "eligibleRoles": ["opencode"],
                "summary": "x" * 3000, "paths": ["src"], "handoffMode": "cold",
                "verifyCommands": [["python", "-m", "verify_fixture"]], "verifyPythonPath": ["support", "src"]}
        checked = dispatch_spec.normalize_dispatch_pool({"cards": [card]})["cards"][0]
        self.assertEqual(checked["summary"], card["summary"])
        self.assertEqual(checked["handoffMode"], "cold")
        for paths in (["../secret"], ["D:/secret"], ["support/**"], ["src", "Src"], ["src"] * 5):
            with self.subTest(paths=paths), self.assertRaisesRegex(ValueError, "bad_verify_python_path"):
                dispatch_spec.normalize_dispatch_pool({"cards": [{**card, "verifyPythonPath": paths}]})
        with self.assertRaisesRegex(ValueError, "invalid_cli_card_text"):
            dispatch_spec.normalize_dispatch_pool({"cards": [{**card, "summary": "x" * 3001}]})

        from trisession.verifier_sandbox import isolated_python_argv

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve()
            for name in checked["verifyPythonPath"]:
                (root / name).mkdir()
                (root / name / "verify_fixture.py").write_text(
                    "import sys\nsys.exit(" + ("0" if name == "support" else "1") + ")\n", encoding="utf-8")
            material = verify_hooks.merge_verify_material(
                None, checked["verifyCommands"], checked["verifyPythonPath"],
            )
            result = verify_hooks.run_lease_verify_hooks(root, material)
            self.assertTrue(result["passed"], result)
            argv = isolated_python_argv(Path(sys.executable), ["-m", "verify_fixture"],
                                        [root / "support", root / "src"], root=root, cwd=root)
            self.assertEqual(subprocess.run(argv, cwd=root, check=False).returncode, 0)
            for command in (["-c", "print(1)"], ["../elsewhere.py"]):
                with self.assertRaises(verify_hooks.VerifyHookError):
                    isolated_python_argv(Path(sys.executable), command, [root / "src"], root=root, cwd=root)

    def test_node_tool_flags_follow_the_verified_script(self):
        args = ["node", "frontend/node_modules/typescript/bin/tsc", "-p", "frontend/tsconfig.json", "--noEmit"]
        self.assertEqual(verify_hooks.normalize_card_verify_commands([args]), [args])
        self.assertEqual(
            verify_hooks.normalize_card_verify_commands(["node node_modules/vite/bin/vite.js build --outDir <temp>"])[0][-1],
            "<temp>",
        )
        for flag in ("-e", "-econsole.log(1)", "--eval=42", "-p", "--print", "-r", "--require",
                     "--import", "--experimental-loader"):
            with self.subTest(flag=flag), self.assertRaises(ValueError):
                verify_hooks.normalize_card_verify_commands([["node", flag, "smoke.cjs"]])

    def test_vite_bridge_strict_flags_and_unmodified_config(self):
        entry = ["node_modules/vite/bin/vite.js", "build", "--outDir", "<temp>"]
        options = ["--config", "vite.config.ts", "--configLoader", "native", "--emptyOutDir", "false",
                   "--mode", "production", "--base", "/frontend/"]
        self.assertEqual(verify_hooks.normalize_card_verify_commands([["node", *entry, *options]]),
                         [["node", *entry, *options]])
        for change in (
            ["--mode", "production", "--mode", "preview"], ["--watch", "true"],
            ["--emptyOutDir", "true"], ["--config", "../vite.config.ts"],
            ["--config", "C:/vite.config.ts"], ["--configLoader", "bundle"],
            ["--base", "//server/path"], ["--outDir", "dist"], ["--require", "loader.cjs"],
        ):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "invalid_cli_card_verify_commands"):
                verify_hooks.normalize_card_verify_commands([["node", *entry, *change]])
        with tempfile.TemporaryDirectory() as t:
            root = Path(t).resolve()
            config = root / "vite.config.ts"
            content = b"export default { build: { target: 'es2022' } };"
            config.write_bytes(content)
            bridge = root / "protected" / "verifier_vite_bridge.cjs"
            temp = root / "lease" / "AC" / "Temp"
            node = root / "protected" / "node.exe"
            argv = verify_hooks.vite_verification_argv(
                node, [*entry, *options], root=root, cwd=root, temp=temp, bridge=bridge, isolated=True,
            )
            self.assertEqual(argv[:4], [str(node), "--preserve-symlinks", "--preserve-symlinks-main", str(bridge)])
            parsed = json.loads(argv[-1])
            self.assertEqual(parsed["outDir"], str(temp))
            self.assertEqual(parsed["configFile"], str(config))
            self.assertEqual(parsed["mode"], "production")
            self.assertEqual(parsed["base"], "/frontend/")
            self.assertTrue(parsed["isolated"])
            self.assertEqual(config.read_bytes(), content)
            self.assertIsNone(verify_hooks.vite_verification_argv(
                node, ["node_modules/typescript/bin/tsc", "--noEmit"], root=root, cwd=root,
                temp=temp, bridge=bridge, isolated=True,
            ))

    def test_cli_default_lead_is_omitted_for_live_resolution(self):
        cli = importlib.import_module("scripts.teamup_cli")
        args = cli.parser().parse_args(["dispatch", "--project", "proj-example", "--prompt", "test", "--dry-run"])
        class Board:
            def call(inner, route, *, data):
                self.assertNotIn("leadRole", data)
                return {"ok": True, "state": "preview"}
        self.assertTrue(cli.run(args, Board())["ok"])

    def test_sleep_mode_holds_only_partial_finals_and_restores_default(self):
        from scripts.approval_window import SleepModeController

        controller = SleepModeController()
        controller.set_enabled(True)
        partial = {"requestId": "final-partial", "displayedDigest": "a",
                   "poolFinal": {"partialSuccess": True}}
        green = {"requestId": "final-green", "displayedDigest": "b",
                 "poolFinal": {"partialSuccess": False}}
        start = {"requestId": "start-next", "displayedDigest": "c"}
        self.assertEqual(controller.filter_actionable([partial, green, start]), [green, start])
        controller.pause_on_partial_success = False
        self.assertEqual(controller.filter_actionable([partial, green]), [partial, green])
        controller.set_enabled(False)
        controller.set_enabled(True)
        self.assertEqual(controller.filter_actionable([partial, green]), [green])

    def test_kimi_401_requires_refresh_token_and_exposes_safe_error(self):
        profile = kimi_renewal.ManagedProfile(Path("."), "mainland-cn", b"", Path("credential.json"))
        token = {"access_token": "fixture-access", "refresh_token": "fixture-refresh",
                 "expires_at": time.time() + 600}
        with patch.object(kimi_renewal, "_read_credential", return_value=json.dumps(token).encode()):
            self.assertFalse(kimi_renewal.due_for_renewal(profile))
            self.assertTrue(kimi_renewal.due_for_renewal(profile, force_on_401=True))
        with patch.object(kimi_renewal, "_read_credential", return_value=b'{"access_token":"fixture"}'):
            self.assertFalse(kimi_renewal.due_for_renewal(profile, force_on_401=True))
        from scripts.teamup_cli import quota_summary

        pool_id = kimi_renewal.POOL_ID
        payload = {"pools": {pool_id: {"status": "refresh_pending", "errorNote": "credential_rejected_401"}},
                   "kimiRenewal": {"poolId": pool_id, "state": "failed", "errorCode": "kimi_renewal_required"}}
        entry = quota_summary(payload)["quotaSummary"][pool_id]
        self.assertEqual(entry["note"], "credential_rejected_401")
        self.assertEqual(entry["errorCode"], "kimi_renewal_required")

    @unittest.skipUnless(os.name == "nt", "requires an NTFS ACL and AppContainer")
    def test_real_mount_acl_worker_transition_and_verifier_grant_revoke(self):
        import uuid

        from trisession.admin_auth import get_current_windows_token_identity
        from trisession.cc_switch_engine import _set_owner_only_dacl
        from trisession.headless_job import run_headless_process
        from trisession.readonly_mounts import mirror_paths, prepare_mirrors
        from trisession.verifier_sandbox import appcontainer_profile, verification_environment
        from trisession.worktree_acl import WindowsWorktreeAcl, _open, _read_acl, _READ_EXECUTE, _DELETE

        service = get_current_windows_token_identity().user_sid
        desktop, verifier = "S-1-5-21-1-2-3-1001", "S-1-5-21-1-2-3-1002"
        with tempfile.TemporaryDirectory(dir=Path.home()) as raw:
            root = Path(raw).resolve()
            _set_owner_only_dacl(root, is_dir=True)
            source, pool, worktree = [root / name for name in ("source", "pool", "worktree")]
            for path in (source, pool, worktree):
                path.mkdir()
            (source / "modules").mkdir()
            (source / "modules" / "marker.txt").write_text("dependency", encoding="utf-8")
            frontend = worktree / "frontend"
            frontend.mkdir()
            (worktree / ".git").write_text("fixture", encoding="utf-8")
            (worktree / "check.cjs").write_text(
                "console.log(require('fs').readFileSync('frontend/node_modules/marker.txt','utf8'));", encoding="utf-8",
            )
            wt = worktree.stat()
            expected = wt.st_dev, wt.st_ino
            config = freeze_mounts(str(source), [{"target": "frontend/node_modules", "source": "modules"}])
            acl = WindowsWorktreeAcl(service, desktop)
            acl.seal(worktree, expected_root=expected)
            acl.mirror_pins = prepare_mirrors(pool, "proj-fixture", str(source), config, acl)
            acl.readonly_mounts = mirror_paths(pool, "proj-fixture", config)
            mirror = Path(acl.readonly_mounts["frontend/node_modules"])
            with _open(mirror / "marker.txt", access=0x20000) as (handle, _):
                self.assertIn((desktop, _READ_EXECUTE, 0x10), _read_acl(handle)[2])
            acl.activate(worktree, expected_root=expected)
            acl.verify(worktree, writable=True, expected_root=expected)
            self.assertTrue(os.path.isjunction(frontend / "node_modules"))
            self.assertEqual((frontend / "node_modules" / "marker.txt").read_text(), "dependency")
            leaf = frontend / "worker-file.txt"
            leaf.write_text("same inherited ACL as a new worker file", encoding="utf-8")
            acl.verify(worktree, writable=True, expected_root=expected)
            with _open(frontend, access=0x20000) as (handle, _):
                rules = [row for row in _read_acl(handle)[2] if row[0] == desktop]
                self.assertTrue(any(flags == 0 and not (rights & _DELETE) for _, rights, flags in rules))
            with _open(leaf, access=0x20000) as (handle, _):
                self.assertTrue(any(sid == desktop and rights & _DELETE for sid, rights, _ in _read_acl(handle)[2]))
            renamed = leaf.rename(frontend / "renamed.txt")
            renamed.unlink()
            acl.seal(worktree, expected_root=expected, require_no_write_handles=True)
            acl.verify(worktree, writable=False, expected_root=expected)
            self.assertFalse(os.path.lexists(frontend / "node_modules"))
            with appcontainer_profile("TeamUpVerify." + uuid.uuid4().hex, provision=True, disposable=True) as sandbox:
                acl.grant_read_only(worktree, verifier, expected_root=expected, package_sid=sandbox.sid)
                try:
                    # This named Job runs at zero capabilities. The only read grant for
                    # the mounted files is to the recorded AppContainer SID.
                    windows = Path(os.environ["SystemRoot"])
                    env = verification_environment(sandbox, windows)
                    def run(command):
                        return run_headless_process(
                            [str(windows / "System32" / "cmd.exe"), "/d", "/c", command],
                            worktree, timeout=5, appcontainer=sandbox, env=env,
                        )
                    self.assertEqual(run(r"type frontend\node_modules\marker.txt").stdout, b"dependency")
                    node = verify_hooks.trusted_node_executable()
                    result = run_headless_process(
                        [str(node), "--preserve-symlinks", "--preserve-symlinks-main", "check.cjs"],
                        worktree, timeout=5, appcontainer=sandbox, env=env,
                    )
                    self.assertEqual((result.exit_code, result.stdout.strip()), (0, b"dependency"), result.stderr.decode(errors="replace"))
                    self.assertNotEqual(run(r"echo denied>frontend\node_modules\marker.txt").exit_code, 0)
                    self.assertNotEqual(run(r"rmdir frontend\node_modules").exit_code, 0)
                finally:
                    acl.revoke_sid(worktree, verifier, expected_root=expected, package_sid=sandbox.sid)
                for path in (mirror, mirror / "marker.txt"):
                    with _open(path, access=0x20000) as (handle, _):
                        self.assertFalse(any(sid == sandbox.sid for sid, _, _ in _read_acl(handle)[2]))
            acl.verify(worktree, writable=False, expected_root=expected, require_no_write_handles=True)
            self.assertFalse(acl.expect_mounted)
            (frontend / "node_modules").mkdir()
            with self.assertRaisesRegex(MountError, "readonly_mount_tampered"):
                acl.seal(worktree, require_no_write_handles=True, expected_root=expected)

    @unittest.skipUnless(os.name == "nt" and os.environ.get("TEAMUP_V242_VITE_DEPS")
                         and os.environ.get("TEAMUP_V242_VITE_PROJECT"), "requires the Windows real Vite fixture")
    def test_real_vite_verifier_uses_original_project_config_and_reaps_job(self):
        import hashlib
        import shutil
        import uuid

        from trisession import verifier_node, verifier_runner
        from trisession.admin_auth import get_current_windows_token_identity
        from trisession.cc_switch_engine import _set_owner_only_dacl
        from trisession.headless_job import job_has_exited, run_headless_process
        from trisession.readonly_mounts import _copy_source, mirror_paths, prepare_mirrors
        from trisession.verifier_sandbox import lease_job_name, lease_package_sid
        from trisession.worktree_acl import WindowsWorktreeAcl, _READ_CONTROL, _WRITE_DAC, _open, _read_acl, _set_acl

        original = Path(os.environ["TEAMUP_V242_VITE_PROJECT"])
        deps = Path(os.environ["TEAMUP_V242_VITE_DEPS"])
        config = (original / "vite.config.ts").read_bytes()
        package = (original / "package.json").read_bytes()
        owner = get_current_windows_token_identity().user_sid
        coordinator, verifier = "S-1-5-21-1-2-3-1001", "S-1-5-21-1-2-3-1002"
        run_id = uuid.uuid4().hex + uuid.uuid4().hex
        sid = lease_package_sid(run_id)
        temporary = tempfile.TemporaryDirectory(prefix="teamup-vite-verifier-", dir=Path.home())
        def cleanup_fixture():
            for attempt in range(10):
                try:
                    temporary.cleanup()
                    return
                except OSError as exc:
                    if exc.winerror not in (32, 145) or attempt == 9:
                        raise
                    time.sleep(0.2)
        self.addCleanup(cleanup_fixture)
        root = Path(temporary.name).resolve()
        _set_owner_only_dacl(root, is_dir=True)
        worktree, pool, runtime = (root / "attempt", root / "pool", root / "verifier-node")
        pin_path = root / "verifier-config" / "node-pins.json"
        for fixture in (worktree, pool, runtime, pin_path.parent):
            fixture.mkdir()
        (root / "sentinel.txt").write_text("outside the lease", encoding="utf-8")
        (worktree / ".git").write_text("fixture", encoding="utf-8")
        (worktree / "vite.config.ts").write_bytes(config)
        (worktree / "package.json").write_bytes(package)
        (worktree / "index.html").write_text('<script type="module" src="/main.tsx"></script>', encoding="utf-8")
        (worktree / "main.tsx").write_text(
            'import React from "react"; import {createRoot} from "react-dom/client"; '
            'createRoot(document.body).render(<h1>Vite verification fixture</h1>);', encoding="utf-8",
        )
        (worktree / "tsconfig.json").write_text(json.dumps({"compilerOptions": {
            "target": "ES2022", "module": "ESNext", "moduleResolution": "bundler",
            "jsx": "react-jsx", "skipLibCheck": True,
        }, "include": ["main.tsx"]}), encoding="utf-8")
        (worktree / "denials.cjs").write_text("""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const denied = {code: /^(EPERM|EACCES)$/};
assert.throws(() => fs.readFileSync('../sentinel.txt'), denied);
assert.throws(() => fs.writeFileSync('forbidden.txt', 'fixture'), denied);
assert.throws(() => fs.writeFileSync('node_modules/forbidden.txt', 'fixture'), denied);
""", encoding="utf-8")
        acl = WindowsWorktreeAcl(owner, coordinator)
        st = worktree.stat()
        expected = (st.st_dev, st.st_ino)
        acl.seal(worktree, expected_root=expected)
        # Pin a dedicated test source so edits by a separate development
        # session cannot change the approved fixture between scans.
        dependency_source = root / "dependency-source"
        dependency_source.mkdir()
        _copy_source(deps, dependency_source)
        mounts = freeze_mounts(str(worktree), [{"target": "node_modules", "source": str(dependency_source)}])
        acl.mirror_pins = prepare_mirrors(pool, "proj-fixture", str(worktree), mounts, acl)
        acl.readonly_mounts = mirror_paths(pool, "proj-fixture", mounts)
        mirror = Path(acl.readonly_mounts["node_modules"])
        content_sha = verify_hooks.compute_worktree_content_sha256(worktree)
        # The installed broker is admin-owned. This isolated fixture is
        # current-user-owned so the regression can run at Medium IL.
        with patch.object(verifier_node, "_ADMINS", owner), patch.object(
            verifier_node, "verify_protected_path", side_effect=lambda candidate, **kw: candidate in (runtime, pin_path),
        ):
            with _open(runtime, access=_READ_CONTROL | _WRITE_DAC) as (handle, _):
                _set_acl(handle, verifier_node._baseline(verifier))
            files = {
                "node.exe": verify_hooks.trusted_node_executable(),
                "verifier_vite_bridge.cjs": Path(verify_hooks.__file__).with_name("verifier_vite_bridge.cjs"),
            }
            pins = {}
            for name, source in files.items():
                target = runtime / name
                shutil.copyfile(source, target)
                pins[name] = hashlib.sha256(target.read_bytes()).hexdigest()
            pin_path.write_text(json.dumps(pins), encoding="ascii")
            acl.grant_read_only(worktree, verifier, expected_root=expected, package_sid=sid)
            try:
                config_sha = "a" * 64
                checks = [
                    {"name": "denials", "command": ["node", "denials.cjs"]},
                    {"name": "tsc", "command": ["node", "node_modules/typescript/bin/tsc", "--noEmit"]},
                    {"name": "vite", "command": ["node", "node_modules/vite/bin/vite.js", "build", "--outDir", "<temp>"]},
                ]
                lease = {"worktreeRoot": str(worktree), "configSha256": config_sha,
                         "worktreeSha256": content_sha, "expectedDev": st.st_dev, "expectedIno": st.st_ino,
                         "runId": run_id, "deadline": time.time() + 160, "verifyMaterial": {
                             "configSha256": config_sha, "minRequired": 3, "checks": checks,
                             "readonlyMounts": acl.readonly_mounts,
                         }}
                bundles = []
                def observed_run(argv, cwd, **kwargs):
                    result = run_headless_process(argv, cwd, **kwargs)
                    self.assertTrue(job_has_exited(lease_job_name(run_id)))
                    if argv[3].endswith("verifier_vite_bridge.cjs"):
                        output = Path(json.loads(argv[-1])["outDir"])
                        self.assertEqual(output.parent.name.casefold(), "ac")
                        bundles.extend((output / "assets").glob("*.js"))
                        self.assertTrue((output / "index.html").is_file())
                        self.assertGreater(bundles[0].stat().st_size, 50000)
                    return result
                with patch("trisession.headless_job.run_headless_process", side_effect=observed_run):
                    result = verifier_runner.execute_lease(lease, node_deployment=(root, verifier))
                self.assertTrue(result["passed"], result)
                self.assertEqual(result["verifyRequiredPassed"], 3)
                self.assertEqual(len(bundles), 1)
            finally:
                acl.revoke_sid(worktree, verifier, expected_root=expected, package_sid=sid)
            for fixture in (mirror, runtime / "node.exe"):
                with _open(fixture, access=_READ_CONTROL) as (handle, _):
                    self.assertNotIn(sid, {entry[0] for entry in _read_acl(handle)[2]})
        self.assertFalse(os.path.lexists(worktree / "node_modules"))
        acl.verify(worktree, writable=False, expected_root=expected, require_no_write_handles=True)
        self.assertEqual(verify_hooks.compute_worktree_content_sha256(worktree), content_sha)
        self.assertEqual((original / "vite.config.ts").read_bytes(), config)

    @unittest.skipUnless(os.name == "nt", "requires NTFS junctions")
    def test_mount_source_rebind_internal_link_and_escape(self):
        from trisession.readonly_mounts import _copy_source

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve()
            workspace, source, external = [root / part for part in ("repo", "source", "external")]
            for directory in (workspace, source, external):
                directory.mkdir()
            (source / "plain").mkdir()
            (source / "plain" / "marker.txt").write_text("dependency", encoding="utf-8")
            attach_junction(workspace / "node_modules", source)
            try:
                with self.assertRaisesRegex(MountError, "readonly_mount_source_reparse") as rejected:
                    freeze_mounts(str(workspace), [{"target": "node_modules", "source": "node_modules"}])
                self.assertEqual(rejected.exception.resolved_target, str(source))
            finally:
                detach_junction(workspace / "node_modules", source)

            config = [{"target": "node_modules", "source": str(source)}]
            attach_junction(source / "inside", source / "plain")
            try:
                frozen = freeze_mounts(str(workspace), config)[0]
                self.assertEqual(len(frozen["fingerprint"]), 64)
                marker = source / "plain" / "marker.txt"
                marker.write_text("different!", encoding="utf-8")
                self.assertNotEqual(freeze_mounts(str(workspace), config)[0]["contentSha256"], frozen["contentSha256"])
                marker.write_text("dependency", encoding="utf-8")
                mirror = root / "mirror"
                mirror.mkdir()
                _copy_source(source, mirror)
                self.assertFalse(os.path.isjunction(mirror / "inside"))
                self.assertEqual((mirror / "inside" / "marker.txt").read_text(), "dependency")
            finally:
                detach_junction(source / "inside", source / "plain")
            attach_junction(source / "escape", external)
            try:
                with self.assertRaisesRegex(MountError, "readonly_mount_source_unverified"):
                    freeze_mounts(str(workspace), config)
            finally:
                detach_junction(source / "escape", external)
            attach_junction(workspace / "mount", source)
            try:
                verify_junction(workspace / "mount", source)
                with self.assertRaisesRegex(MountError, "readonly_mount_tampered"):
                    verify_junction(workspace / "mount", external)
            finally:
                detach_junction(workspace / "mount", source)


if __name__ == "__main__":
    unittest.main()
