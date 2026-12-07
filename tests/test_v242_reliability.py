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
        self.assertIn(":11: check failed, preserve the rest", saved["outputPreview"])
        self.assertNotIn("discarded noise", saved["outputPreview"])
        self.assertTrue(verify_hooks.valid_verify_failure(saved))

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
        from trisession.worktree_acl import WindowsWorktreeAcl, _open, _read_acl, _READ_EXECUTE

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
            (worktree / ".git").write_text("fixture", encoding="utf-8")
            (worktree / "check.cjs").write_text(
                "console.log(require('fs').readFileSync('node_modules/marker.txt','utf8'));", encoding="utf-8",
            )
            wt = worktree.stat()
            expected = wt.st_dev, wt.st_ino
            config = freeze_mounts(str(source), [{"target": "node_modules", "source": "modules"}])
            acl = WindowsWorktreeAcl(service, desktop)
            acl.seal(worktree, expected_root=expected)
            acl.mirror_pins = prepare_mirrors(pool, "proj-fixture", str(source), config, acl)
            acl.readonly_mounts = mirror_paths(pool, "proj-fixture", config)
            mirror = Path(acl.readonly_mounts["node_modules"])
            with _open(mirror / "marker.txt", access=0x20000) as (handle, _):
                self.assertIn((desktop, _READ_EXECUTE, 0x10), _read_acl(handle)[2])
            acl.activate(worktree, expected_root=expected)
            acl.verify(worktree, writable=True, expected_root=expected)
            self.assertTrue(os.path.isjunction(worktree / "node_modules"))
            self.assertEqual((worktree / "node_modules" / "marker.txt").read_text(), "dependency")
            acl.seal(worktree, expected_root=expected, require_no_write_handles=True)
            acl.verify(worktree, writable=False, expected_root=expected)
            self.assertFalse(os.path.lexists(worktree / "node_modules"))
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
                    self.assertEqual(run(r"type node_modules\marker.txt").stdout, b"dependency")
                    node = verify_hooks.trusted_node_executable()
                    result = run_headless_process(
                        [str(node), "--preserve-symlinks", "--preserve-symlinks-main", "check.cjs"],
                        worktree, timeout=5, appcontainer=sandbox, env=env,
                    )
                    self.assertEqual((result.exit_code, result.stdout.strip()), (0, b"dependency"), result.stderr.decode(errors="replace"))
                    self.assertNotEqual(run(r"echo denied>node_modules\marker.txt").exit_code, 0)
                    self.assertNotEqual(run(r"rmdir node_modules").exit_code, 0)
                finally:
                    acl.revoke_sid(worktree, verifier, expected_root=expected, package_sid=sandbox.sid)
                for path in (mirror, mirror / "marker.txt"):
                    with _open(path, access=0x20000) as (handle, _):
                        self.assertFalse(any(sid == sandbox.sid for sid, _, _ in _read_acl(handle)[2]))
            acl.verify(worktree, writable=False, expected_root=expected, require_no_write_handles=True)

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
