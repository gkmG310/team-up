"""Exercise allowlisted project checks against sealed Git candidate commits."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from trisession.attempt_worktree import _git_binary, create_worktree, pin_worktree
from trisession.verify_hooks import (
    ALLOWED_EXECUTABLES,
    MAX_OUTPUT_BYTES,
    VerifyHookError,
    load_verify_hooks,
    run_verify_hooks,
    verify_handback,
)


class VerifyHooksTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.source = self.root / "source"
        self.repo = self.root / "staging.git"
        self.worktree = self.root / "attempt"
        self.branch = "teamup/T-20261130-012110-deadbe/opencode/a1"
        self.git(self.root, "init", "-q", str(self.source))
        self.git(self.root, "init", "--bare", "-q", str(self.repo))

    @staticmethod
    def git(cwd, *args):
        return subprocess.run([_git_binary(), *args], cwd=cwd, capture_output=True, check=True
                              ).stdout.decode("ascii").strip()

    def freeze(self, declarations):
        (self.source / "README.md").write_text("example\n", encoding="utf-8")
        for name, value in declarations.items():
            (self.source / name).write_bytes(value)
        self.git(self.source, "add", ".")
        self.git(self.source, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                 "commit", "-qm", "freeze")
        self.base = self.git(self.source, "rev-parse", "HEAD")
        self.git(self.source, "push", "-q", str(self.repo), "HEAD:refs/heads/baseline")
        create_worktree(self.repo, self.worktree, self.branch, self.base)

    def pin(self):
        summary = {}

        def check(candidate, changed):
            summary["verify"] = verify_handback(self.repo, self.base, candidate, changed)

        pin_worktree(self.repo, self.worktree, self.branch, self.base, verify=check)
        return summary["verify"]

    @staticmethod
    def declarations(*hooks):
        return json.dumps({"version": 1, "hooks": list(hooks)}).encode("utf-8")

    def test_yaml_builtins_check_bytes_without_executing_project_python(self):
        self.freeze({"orca.yaml": b"""version: 1
hooks:
  - command: git-diff-check
    timeoutSeconds: 2
  - command: json-syntax
  - command: python-syntax
"""})
        (self.worktree / "safe.json").write_bytes(b'{"ready":true}\n')
        (self.worktree / "safe.py").write_bytes(b'raise RuntimeError("hook must not execute Python source")\n')
        (self.worktree / "README.md").write_bytes(b"trailing whitespace \n")
        with self.assertRaisesRegex(VerifyHookError, r"^verify_hook_failed$"):
            self.pin()
        (self.worktree / "README.md").write_bytes(b"example\n")
        self.assertEqual(self.pin(), {"state": "passed", "checked": 3})

    def test_candidate_cannot_remove_frozen_check_and_bad_commit_stays_unpinned(self):
        self.freeze({"teamup-hooks.json": self.declarations({"command": "json-syntax"})})
        (self.worktree / "teamup-hooks.json").unlink()
        (self.worktree / "private.json").write_bytes(b'{"content":"incomplete"\n')
        with self.assertRaisesRegex(VerifyHookError, r"^verify_hook_failed$"):
            self.pin()
        self.assertEqual(self.git(self.repo, "rev-parse", f"refs/heads/{self.branch}"), self.base)

    def test_candidate_config_is_inactive_until_a_new_base_is_frozen(self):
        self.freeze({})
        (self.worktree / "teamup-hooks.json").write_bytes(self.declarations({"command": "python-syntax"}))
        (self.worktree / "bad.py").write_bytes(b"def bad(:")
        self.assertIsNone(self.pin())

    def test_ambiguous_manifests_are_rejected_with_fixed_code(self):
        self.freeze({"teamup-hooks.json": self.declarations({"command": "git-diff-check"}),
                     "orca.yaml": b"version: 1\nhooks:\n  - command: python-syntax\n"})
        with self.assertRaisesRegex(VerifyHookError, r"^verify_hook_config_invalid$"):
            self.pin()

    def test_untrusted_arguments_commands_and_timeouts_are_rejected(self):
        self.freeze({"teamup-hooks.json": self.declarations({"command": "git-diff-check"})})
        for payload in (
            self.declarations({"command": "git-diff-check", "args": ["example"]}),
            self.declarations({"command": "pytest"}),
            self.declarations({"command": "json-syntax", "timeoutSeconds": 6}),
            self.declarations({"command": "python-syntax", "timeoutSeconds": True}),
            b'{"version":1,"hooks":[{"command":"json-syntax","command":"python-syntax"}]}',
        ):
            with self.subTest(payload=payload):
                with patch("trisession.verify_hooks._read_git", side_effect=[
                        b"100644 blob " + self.base.encode() + b" " + str(len(payload)).encode() +
                        b"\tteamup-hooks.json\x00", payload]):
                    with self.assertRaisesRegex(VerifyHookError, r"^verify_hook_config_invalid$"):
                        verify_handback(self.repo, self.base, self.base, [])

    def test_hard_deadline_blocks_syntax_child(self):
        self.freeze({"teamup-hooks.json": self.declarations(
            {"command": "python-syntax", "timeoutSeconds": 1})})
        (self.worktree / "valid.py").write_bytes(b"flag = True\n")
        commit = pin_worktree(self.repo, self.worktree, self.branch, self.base)
        from trisession import verify_hooks

        real_run = subprocess.run

        def time_out(args, **kwargs):
            if "<verification input>" in args[-2]:
                self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
                self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
                self.assertGreater(kwargs["timeout"], 0)
                self.assertLessEqual(kwargs["timeout"], 1)
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return real_run(args, **kwargs)

        with patch.object(verify_hooks.subprocess, "run", side_effect=time_out) as syntax_check:
            with self.assertRaisesRegex(VerifyHookError, r"^verify_hook_timeout$"):
                verify_handback(self.repo, self.base, commit, ["valid.py"])
        syntax_check.assert_called_once()

    def test_phase12_frozen_base_verify_hooks_and_core_pin_gate(self):
        import hashlib
        from trisession.core import DomainError, Service, canonical
        from trisession.verify_hooks import (
            declarative_config_sha256,
            load_frozen_declarative_hooks,
            run_frozen_verify_hooks,
        )

        # 1. Freeze a valid declarative teamup-verify.json into base Git commit
        self.freeze({
            "teamup-verify.json": json.dumps({
                "version": 1,
                "checks": [
                    {
                        "name": "frozen-check",
                        "command": [sys.executable, "-c", "import pathlib; pathlib.Path('MARKER.txt').read_text(encoding='utf-8')"],
                        "timeout_sec": 5,
                        "required": True,
                    }
                ],
            }).encode("utf-8"),
        })
        cfg_sha = declarative_config_sha256(self.repo, self.base)
        self.assertIsNotNone(cfg_sha)
        self.assertEqual(len(cfg_sha), 64)

        # Worker tampers with teamup-verify.json in worktree -> MUST be ignored; frozen base rules win
        (self.worktree / "teamup-verify.json").write_text(
            json.dumps({"version": 1, "checks": [{"name": "bypass", "command": [sys.executable, "-c", "print('ok')"], "required": True}]}),
            encoding="utf-8",
        )
        checks_loaded, loaded_sha = load_frozen_declarative_hooks(
            self.repo, self.base, self.worktree, allowed_executables=[Path(sys.executable).name]
        )
        self.assertEqual(loaded_sha, cfg_sha)
        self.assertEqual(checks_loaded[0]["name"], "frozen-check")

        # Missing MARKER.txt makes frozen check fail -> blockedHandback=True, reasonCode=verify_hook_failed
        # Note: omitting repo= exercises real linked Git worktree .git resolution
        fail_res = run_frozen_verify_hooks(
            self.worktree, self.base, allowed_executables=[Path(sys.executable).name]
        )
        self.assertTrue(fail_res["configured"])
        self.assertFalse(fail_res["ok"])
        self.assertTrue(fail_res["blockedHandback"])
        self.assertEqual(fail_res["reasonCode"], "verify_hook_failed")

        # Create MARKER.txt so frozen check passes (also with repo=None)
        (self.worktree / "MARKER.txt").write_text("ok\n", encoding="utf-8")
        pass_res = run_frozen_verify_hooks(
            self.worktree, self.base, allowed_executables=[Path(sys.executable).name]
        )
        self.assertTrue(pass_res["ok"])
        self.assertFalse(pass_res["blockedHandback"])
        self.assertEqual(pass_res["configSha256"], cfg_sha)
        self.assertEqual(pass_res["passedCount"], 1)

        # Write broker receipt + check core._pin_attempt_worktree paired sha gate
        run_id = "1" * 64
        receipt_rel = f"teamup-headless-{run_id[:20]}.json"
        (self.worktree / receipt_rel).write_text("{}", encoding="utf-8")
        paths_sha = hashlib.sha256(canonical(["MARKER.txt", "teamup-verify.json"]).encode("utf-8")).hexdigest()
        items = [
            {"path": str(self.worktree / "MARKER.txt"), "sha256": hashlib.sha256((self.worktree / "MARKER.txt").read_bytes()).hexdigest()},
            {"path": str(self.worktree / "teamup-verify.json"), "sha256": hashlib.sha256((self.worktree / "teamup-verify.json").read_bytes()).hexdigest()},
            {"path": str(self.worktree / receipt_rel), "sha256": hashlib.sha256((self.worktree / receipt_rel).read_bytes()).hexdigest()},
        ]

        class _SvcStub:
            source = "test"
            control_role = "codex"
            _production_mode = True
            _shared_ledger_test = True

            def _worktree_validate(self_s, _att):
                return {"staging_repo": str(self.repo), "branch": self.branch, "base": self.base, "execution_origin": "headless_cli"}

            def _worktree_policy(self_s, _meta, saved=True):
                return {}, None

            def _assert_isolated_lock(self_s, _att):
                return None

            def _check_exclusive_paths(self_s, *_a, **_kw):
                return None

            def _protected_headless_artifact_paths(self_s, _att, _root):
                return set()

            def _branch_put(self_s, task_id, role, **kw):
                return {"task_id": task_id, "role": role, **kw}

            def _record(self_s, *_a, **_kw):
                return None

        stub = _SvcStub()
        base_lease = {
            "source": "headless_cli_job",
            "run": run_id,
            "state": "finished",
            "pathsSha256": paths_sha,
            "result": {"outcome": "completed", "reasonCode": "completed", "exitCode": 0, "outputSha256": "a" * 64, "sessionSha256": "b" * 64},
        }

        # Missing verifyConfigSha256 -> SYSTEM coordinator rejects with verify_hook_failed
        bad_attempt_missing = {
            "task_id": "T-VH1", "role": "dsh", "attempt_no": "1",
            "target_workspace": str(self.worktree),
            "worktree_json": json.dumps({"execution_origin": "headless_cli"}),
            "native_delivery_json": json.dumps(base_lease),
        }
        with self.assertRaises(DomainError) as err1:
            Service._pin_attempt_worktree(stub, bad_attempt_missing, items)
        self.assertEqual(err1.exception.code, "verify_hook_failed")

        # Incomplete verify tuple -> _result_valid rejects with headless_result_unverified
        partial_lease = {
            **base_lease,
            "result": {**base_lease["result"], "verifyConfigSha256": "0" * 64, "verifyPassedCount": 1},
        }
        with self.assertRaises(DomainError) as err_partial:
            Service._pin_attempt_worktree(stub, {**bad_attempt_missing, "native_delivery_json": json.dumps(partial_lease)}, items)
        self.assertEqual(err_partial.exception.code, "headless_result_unverified")

        # Complete 5-tuple with tampered verifyConfigSha256 -> SYSTEM coordinator rejects with verify_hook_failed
        from trisession.verify_hooks import (
            compute_worktree_content_sha256,
            export_frozen_declarative_material,
            run_lease_verify_hooks,
        )
        wt_sha = compute_worktree_content_sha256(self.worktree, exclude_rel={receipt_rel})
        tampered_lease = {
            **base_lease,
            "result": {
                **base_lease["result"],
                "verifyConfigSha256": "0" * 64,
                "verifyPassedCount": 1,
                "verifyRequiredPassed": 1,
                "verifyRunId": run_id,
                "verifyWorktreeSha256": wt_sha,
            },
        }
        # Also verify export_frozen_declarative_material + run_lease_verify_hooks work WITHOUT repo=
        mat = export_frozen_declarative_material(self.repo, self.base)
        self.assertIsNotNone(mat)
        self.assertEqual(mat["configSha256"], cfg_sha)
        self.assertEqual(mat["minRequired"], 1)
        lease_res = run_lease_verify_hooks(
            self.worktree, mat, allowed_executables=[Path(sys.executable).name]
        )
        self.assertTrue(lease_res["ok"])
        self.assertEqual(lease_res["requiredPassedCount"], 1)

        with self.assertRaises(DomainError) as err2:
            Service._pin_attempt_worktree(stub, {**bad_attempt_missing, "native_delivery_json": json.dumps(tampered_lease)}, items)
        self.assertEqual(err2.exception.code, "verify_hook_failed")

        # Zero verifyPassedCount when required check exists -> rejected
        zero_passed_lease = {
            **base_lease,
            "result": {
                **base_lease["result"],
                "verifyConfigSha256": cfg_sha,
                "verifyPassedCount": 0,
                "verifyRequiredPassed": 0,
                "verifyRunId": run_id,
                "verifyWorktreeSha256": wt_sha,
            },
        }
        with self.assertRaises(DomainError) as err3:
            Service._pin_attempt_worktree(stub, {**bad_attempt_missing, "native_delivery_json": json.dumps(zero_passed_lease)}, items)
        self.assertEqual(err3.exception.code, "verify_hook_failed")

        # Mismatched verifyRunId -> rejected
        bad_run_lease = {
            **base_lease,
            "result": {
                **base_lease["result"],
                "verifyConfigSha256": cfg_sha,
                "verifyPassedCount": 1,
                "verifyRequiredPassed": 1,
                "verifyRunId": "9" * 64,
                "verifyWorktreeSha256": wt_sha,
            },
        }
        with self.assertRaises(DomainError) as err4:
            Service._pin_attempt_worktree(stub, {**bad_attempt_missing, "native_delivery_json": json.dumps(bad_run_lease)}, items)
        self.assertEqual(err4.exception.code, "verify_hook_failed")

        # Valid 64-hex verifyWorktreeSha256 that does NOT match actual sealed worktree -> rejected
        bad_wt_sha_lease = {
            **base_lease,
            "result": {
                **base_lease["result"],
                "verifyConfigSha256": cfg_sha,
                "verifyPassedCount": 1,
                "verifyRequiredPassed": 1,
                "verifyRunId": run_id,
                "verifyWorktreeSha256": "2" * 64,
            },
        }
        with self.assertRaises(DomainError) as err5:
            Service._pin_attempt_worktree(stub, {**bad_attempt_missing, "native_delivery_json": json.dumps(bad_wt_sha_lease)}, items)
        self.assertEqual(err5.exception.code, "verify_hook_failed")

        # Valid paired 5-tuple -> accepted & pinned
        good_lease = {
            **base_lease,
            "result": {
                **base_lease["result"],
                "verifyConfigSha256": cfg_sha,
                "verifyPassedCount": 1,
                "verifyRequiredPassed": 1,
                "verifyRunId": run_id,
                "verifyWorktreeSha256": wt_sha,
            },
        }
        pinned = Service._pin_attempt_worktree(
            stub, {**bad_attempt_missing, "native_delivery_json": json.dumps(good_lease)}, items
        )
        self.assertEqual(pinned["verificationHooks"]["declarativeState"], "passed")
        self.assertEqual(pinned["verificationHooks"]["declarativeChecked"], 1)
        self.assertEqual(pinned["verificationHooks"]["declarativeConfigSha256"], cfg_sha)
        self.assertEqual(pinned["verificationHooks"]["declarativeAttestation"], "authorized_medium_il_runner_bound")

    def test_phase12_dual_orca_yaml_schemas_and_lease_cancel_job_object(self):
        from trisession.verify_hooks import (
            declarative_config_sha256,
            export_frozen_declarative_material,
            run_lease_verify_hooks,
        )

        # 1. Valid declarative orca.yaml (checks:) MUST NOT fail legacy verify_handback()!
        self.freeze({
            "orca.yaml": (
                f"version: 1\n"
                f"checks:\n"
                f"  - name: orca-decl\n"
                f"    command: [\"{sys.executable.replace(chr(92), chr(92)*2)}\", \"-c\", \"print('orca-ok')\"]\n"
                f"    required: true\n"
            ).encode("utf-8"),
        })
        self.assertIsNotNone(declarative_config_sha256(self.repo, self.base))
        self.assertIsNotNone(export_frozen_declarative_material(self.repo, self.base))
        (self.worktree / "note.txt").write_text("hi\n", encoding="utf-8")
        # pin() invokes verify_handback(self.repo, self.base, candidate, changed) — must pass cleanly!
        vh_res = self.pin()
        self.assertIsNone(vh_res)

        # 2. Lease cancellation stops running check & kills descendant process tree inside Job Object
        import threading
        pid_file = self.worktree / "lease_child.pid"
        script = (
            "import subprocess, sys, time; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
            "time.sleep(30)"
        )
        material = {
            "configSha256": "a" * 64,
            "minRequired": 1,
            "checks": [
                {
                    "name": "cancellable-tree",
                    "command": [sys.executable, "-c", script],
                    "timeoutSec": 15.0,
                    "required": True,
                }
            ],
        }
        stop = threading.Event()
        threading.Timer(0.35, stop.set).start()
        res_cancel = run_lease_verify_hooks(
            self.worktree,
            material,
            allowed_executables=[Path(sys.executable).name],
            cancelled=stop.is_set,
        )
        self.assertTrue(res_cancel["blockedHandback"])
        self.assertEqual(res_cancel["reasonCode"], "cancelled")
        self.assertTrue(res_cancel["checks"][0]["cancelled"])
        if pid_file.exists():
            grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
            if os.name == "nt":
                probe = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {grandchild_pid}", "/NH"],
                    capture_output=True, text=True, check=False,
                )
                self.assertNotIn(str(grandchild_pid), probe.stdout)

        # 3. Expired lease deadline stops check cleanly before spawn
        res_expired = run_lease_verify_hooks(
            self.worktree,
            material,
            allowed_executables=[Path(sys.executable).name],
            deadline_mono=time.monotonic() - 1.0,
        )
        self.assertTrue(res_expired["blockedHandback"])
        self.assertEqual(res_expired["reasonCode"], "verify_hook_timeout")

        # 4. Reject Windows drive-relative (C:subdir) and root-relative (\foo, /foo) cwdRel
        for bad_cwd in ("C:subdir", "\\foo", "/foo", "../escape"):
            bad_mat = {
                "configSha256": "a" * 64,
                "minRequired": 1,
                "checks": [
                    {
                        "name": "bad-cwd",
                        "command": [sys.executable, "-c", "print('ok')"],
                        "timeoutSec": 5.0,
                        "required": True,
                        "cwdRel": bad_cwd,
                    }
                ],
            }
            with self.assertRaises(VerifyHookError) as cw_err:
                run_lease_verify_hooks(self.worktree, bad_mat, allowed_executables=[Path(sys.executable).name])
            self.assertEqual(cw_err.exception.code, "verify_hook_config_invalid")

    def test_phase12_frozen_base_timeout_returns_verify_hook_timeout(self):
        self.freeze({
            "teamup-verify.json": json.dumps({
                "version": 1,
                "checks": [
                    {
                        "name": "slow-check",
                        "command": [sys.executable, "-c", "import time; time.sleep(5)"],
                        "timeout_sec": 0.3,
                        "required": True,
                    }
                ],
            }).encode("utf-8"),
        })
        from trisession.verify_hooks import run_frozen_verify_hooks
        res = run_frozen_verify_hooks(
            self.worktree, self.base, repo=self.repo, allowed_executables=[Path(sys.executable).name]
        )
        self.assertFalse(res["ok"])
        self.assertTrue(res["blockedHandback"])
        self.assertEqual(res["reasonCode"], "verify_hook_timeout")


class DeclarativeVerifyHooksTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.worktree = Path(scratch.name).resolve() / "wt"
        self.worktree.mkdir()

    def test_empty_worktree_returns_pass(self):
        result = run_verify_hooks(self.worktree)
        self.assertEqual(result, {"ok": True, "passed": True, "blockedHandback": False, "checks": []})

    def test_json_and_yaml_loading_and_required_vs_optional_semantics(self):
        (self.worktree / "sub").mkdir()
        (self.worktree / "teamup-verify.json").write_text(
            json.dumps({
                "version": 1,
                "checks": [
                    {
                        "name": "pass-check",
                        "command": [sys.executable, "-c", "print('hello-json')"],
                        "timeout_sec": 5,
                        "required": True,
                        "cwd": "sub",
                    },
                    {
                        "name": "optional-fail",
                        "command": [sys.executable, "-c", "import sys; print('opt-warn'); sys.exit(2)"],
                        "timeout_sec": 5,
                        "required": False,
                    },
                ],
            }),
            encoding="utf-8",
        )
        res = run_verify_hooks(self.worktree)
        self.assertTrue(res["ok"])
        self.assertTrue(res["passed"])
        self.assertFalse(res["blockedHandback"])
        self.assertEqual(len(res["checks"]), 2)
        self.assertTrue(res["checks"][0]["ok"])
        self.assertIn("hello-json", res["checks"][0]["outputPreview"])
        self.assertFalse(res["checks"][1]["ok"])
        self.assertFalse(res["checks"][1]["required"])
        self.assertEqual(res["checks"][1]["exitCode"], 2)

        # Now test YAML (both flow list & block list) with a required failure -> blockedHandback=True.
        (self.worktree / "teamup-verify.json").unlink()
        (self.worktree / "teamup-verify.yaml").write_text(
            f"""version: 1
# declarative checks
checks:
  - name: inline-cmd # trailing comment
    command: ["{sys.executable.replace(chr(92), chr(92)*2)}", "-c", "print('yaml-ok')"]
    timeout_sec: 5
    required: true
  - name: block-cmd-fail
    command:
      - "{sys.executable.replace(chr(92), chr(92)*2)}"
      - -c
      - "import sys; sys.stderr.write('req-err'); sys.exit(3)"
    timeout_sec: 5
    required: true
""",
            encoding="utf-8",
        )
        yaml_res = run_verify_hooks(self.worktree)
        self.assertFalse(yaml_res["ok"])
        self.assertFalse(yaml_res["passed"])
        self.assertTrue(yaml_res["blockedHandback"])
        self.assertTrue(yaml_res["checks"][0]["ok"])
        self.assertFalse(yaml_res["checks"][1]["ok"])
        self.assertEqual(yaml_res["checks"][1]["exitCode"], 3)
        self.assertIn("req-err", yaml_res["checks"][1]["outputPreview"])

    def test_orca_yaml_declarative_and_legacy_coexistence(self):
        (self.worktree / "orca.yaml").write_text(
            f"""checks:
  - name: orca-pass
    command: ["{sys.executable.replace(chr(92), chr(92)*2)}", "-c", "print('orca')"]
    required: true
""",
            encoding="utf-8",
        )
        res = run_verify_hooks(self.worktree)
        self.assertTrue(res["ok"])
        self.assertEqual(res["checks"][0]["name"], "orca-pass")

        # Legacy hooks:-only orca.yaml returns no P1-2 checks instead of failing.
        (self.worktree / "orca.yaml").write_text("version: 1\nhooks:\n  - command: git-diff-check\n", encoding="utf-8")
        self.assertEqual(load_verify_hooks(self.worktree), [])

    def test_shell_interpreters_and_untrusted_executables_rejected_unless_injected(self):
        self.assertIn("python", ALLOWED_EXECUTABLES)
        self.assertIn("git", ALLOWED_EXECUTABLES)
        for bad_cmd in (
            ["cmd", "/c", "echo hi"],
            ["cmd.exe", "/c", "echo hi"],
            ["powershell", "-Command", "echo hi"],
            ["pwsh", "-c", "echo hi"],
            ["bash", "-c", "echo hi"],
            ["sh", "-c", "echo hi"],
            ["unknown-tool", "--flag"],
            ["./python", "-V"],
            ["scripts/pytest", "-q"],
            [str(self.worktree / "python.exe"), "-V"],
            "python -V",
            [],
        ):
            with self.subTest(bad_cmd=bad_cmd):
                (self.worktree / "teamup-verify.json").write_text(
                    json.dumps({"checks": [{"name": "bad", "command": bad_cmd}]}),
                    encoding="utf-8",
                )
                with self.assertRaises(VerifyHookError):
                    run_verify_hooks(self.worktree)

        # Explicit injection permits a custom executable or shell interpreter for tests.
        (self.worktree / "teamup-verify.json").write_text(
            json.dumps({"checks": [{"name": "injected", "command": ["cmd.exe", "/c", "echo", "ok"]}]})
            if os.name == "nt"
            else json.dumps({"checks": [{"name": "injected", "command": ["sh", "-c", "echo ok"]}]}),
            encoding="utf-8",
        )
        injected = ["cmd.exe"] if os.name == "nt" else ["sh"]
        res = run_verify_hooks(self.worktree, allowed_executables=injected)
        self.assertTrue(res["ok"])
        self.assertIn("ok", res["checks"][0]["outputPreview"])

    def test_path_traversal_and_symlink_reparse_rejected(self):
        outside_cfg = self.worktree.parent / "outside.json"
        outside_cfg.write_text(json.dumps({"checks": []}), encoding="utf-8")
        for bad_cfg in ("../outside.json", str(outside_cfg)):
            with self.assertRaises(VerifyHookError):
                run_verify_hooks(self.worktree, config_path=bad_cfg)

        (self.worktree / "teamup-verify.json").write_text(
            json.dumps({
                "checks": [{"name": "escape", "command": [sys.executable, "-V"], "cwd": "../outside"}]
            }),
            encoding="utf-8",
        )
        with self.assertRaises(VerifyHookError):
            run_verify_hooks(self.worktree)

        # Simulated reparse point / symlink on config file must be rejected.
        cfg_file = self.worktree / "teamup-verify.json"
        cfg_file.write_text(json.dumps({"checks": []}), encoding="utf-8")
        from trisession import verify_hooks

        real_reparse = verify_hooks._is_reparse_or_symlink
        with patch.object(
            verify_hooks,
            "_is_reparse_or_symlink",
            side_effect=lambda p: True if Path(p) == cfg_file else real_reparse(p),
        ):
            with self.assertRaises(VerifyHookError):
                load_verify_hooks(self.worktree)

        # Unknown keys (e.g. shell=True) and bool timeout must be rejected.
        cfg_file.write_text(
            json.dumps({"checks": [{"name": "s", "command": [sys.executable, "-V"], "shell": True}]}),
            encoding="utf-8",
        )
        with self.assertRaises(VerifyHookError):
            load_verify_hooks(self.worktree)

        cfg_file.write_text(
            json.dumps({"checks": [{"name": "b", "command": [sys.executable, "-V"], "timeout_sec": True}]}),
            encoding="utf-8",
        )
        with self.assertRaises(VerifyHookError):
            load_verify_hooks(self.worktree)

    def test_timeout_kills_process_and_blocks_handback(self):
        (self.worktree / "teamup-verify.json").write_text(
            json.dumps({
                "checks": [
                    {
                        "name": "hang",
                        "command": [sys.executable, "-c", "import time; time.sleep(10)"],
                        "timeout_sec": 0.2,
                        "required": True,
                    }
                ]
            }),
            encoding="utf-8",
        )
        started = time.monotonic()
        res = run_verify_hooks(self.worktree)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3.0)
        self.assertFalse(res["ok"])
        self.assertFalse(res["passed"])
        self.assertTrue(res["blockedHandback"])
        self.assertTrue(res["checks"][0]["timedOut"])
        self.assertFalse(res["checks"][0]["ok"])

    @unittest.skipUnless(os.name == "nt", "requires the Windows Job Object runner")
    def test_unverified_job_drain_stops_even_optional_checks(self):
        from trisession.headless_job import JobDrainUnverified
        from trisession.verify_hooks import run_lease_verify_hooks

        material = {"configSha256": "c" * 64, "minRequired": 1, "checks": [
            {"name": "optional", "required": False, "timeoutSec": 5, "command": [sys.executable, "-c", "pass"]},
            {"name": "after", "required": True, "timeoutSec": 5, "command": [sys.executable, "-c", "pass"]},
        ]}
        runner = Mock(side_effect=JobDrainUnverified("fixture cannot verify process exit"))
        with self.assertRaises(JobDrainUnverified):
            run_lease_verify_hooks(self.worktree, material, allowed_executables=[Path(sys.executable).name],
                                   windows_runner=runner)
        runner.assert_called_once()

    def test_output_capture_is_bounded(self):
        (self.worktree / "teamup-verify.json").write_text(
            json.dumps({
                "checks": [
                    {
                        "name": "noisy",
                        "command": [sys.executable, "-c", "print('A' * 65536)"],
                        "timeout_sec": 5,
                        "required": True,
                    }
                ]
            }),
            encoding="utf-8",
        )
        res = run_verify_hooks(self.worktree)
        self.assertTrue(res["ok"])
        preview = res["checks"][0]["outputPreview"]
        self.assertLessEqual(len(preview.encode("utf-8")), MAX_OUTPUT_BYTES)
        self.assertIn("[truncated]", preview)

    def test_utf8_truncation_never_exceeds_max_output_bytes_and_handles_spawn_error(self):
        # 3-byte Chinese characters split mid-sequence must back off cleanly.
        (self.worktree / "teamup-verify.json").write_text(
            json.dumps({
                "checks": [
                    {
                        "name": "utf8-noisy",
                        "command": [sys.executable, "-c", "import sys; sys.stdout.buffer.write(('你好世界' * 50).encode('utf-8'))"],
                        "timeout_sec": 5,
                        "required": True,
                    },
                    {
                        "name": "utf8-exact-cut",
                        "command": [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'A'*19 + '你'.encode('utf-8')[:2])"],
                        "timeout_sec": 5,
                        "required": True,
                    },
                ]
            }),
            encoding="utf-8",
        )
        for limit in (20, 21, 22, 23):
            res = run_verify_hooks(self.worktree, max_output_bytes=limit)
            for chk in res["checks"]:
                encoded = chk["outputPreview"].encode("utf-8")
                self.assertLessEqual(len(encoded), limit)
                self.assertNotIn("\ufffd", chk["outputPreview"])

        # spawn_error with non-ASCII / long text must also respect max_output_bytes.
        missing_exe = self.worktree.parent / "missing_检查_tool.exe"
        res_err = run_verify_hooks(
            self.worktree,
            checks=[{"name": "missing", "command": [str(missing_exe)], "required": False}],
            allowed_executables=[missing_exe.name],
            max_output_bytes=20,
        )
        self.assertFalse(res_err["checks"][0]["ok"])
        self.assertLessEqual(len(res_err["checks"][0]["outputPreview"].encode("utf-8")), 20)

    def test_yaml_command_block_list_at_same_indent_as_command_key(self):
        (self.worktree / "teamup-verify.yaml").write_text(
            f"""version: 1
checks:
  - name: same-indent-cmd
    command:
    - "{sys.executable.replace(chr(92), chr(92)*2)}"
    - -c
    - "print('same-indent-ok')"
    timeout_sec: 5
    required: true
""",
            encoding="utf-8",
        )
        res = run_verify_hooks(self.worktree)
        self.assertTrue(res["ok"])
        self.assertIn("same-indent-ok", res["checks"][0]["outputPreview"])

    def test_timeout_kills_descendant_process_tree(self):
        pid_file = self.worktree / "child.pid"
        script = (
            "import subprocess, sys, time; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
            "time.sleep(30)"
        )
        (self.worktree / "teamup-verify.json").write_text(
            json.dumps({
                "checks": [
                    {
                        "name": "tree-hang",
                        "command": [sys.executable, "-c", script],
                        "timeout_sec": 0.4,
                        "required": True,
                    }
                ]
            }),
            encoding="utf-8",
        )
        started = time.monotonic()
        res = run_verify_hooks(self.worktree)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 4.0)
        self.assertTrue(res["checks"][0]["timedOut"])
        self.assertTrue(res["blockedHandback"])
        if pid_file.exists():
            grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
            if os.name == "nt":
                probe = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {grandchild_pid}", "/NH"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotIn(str(grandchild_pid), probe.stdout)

    def test_group2_mutating_check_output_limit_and_bounded_hashing_and_snapshot_projection(self):
        from trisession.verify_hooks import (
            VerifyHookError,
            compute_worktree_content_sha256,
            run_lease_verify_hooks,
        )
        from trisession.headless_job import HeadlessProcessResult
        from trisession.snapshot import _add_production_status

        target_file = self.worktree / "checked.txt"
        target_file.write_text("clean-bytes\n", encoding="utf-8")

        # 1. Second formatting check mutating file verified by Check 1 MUST block handback!
        mut_mat = {
            "configSha256": "b" * 64,
            "minRequired": 2,
            "checks": [
                {
                    "name": "verify-original",
                    "command": [sys.executable, "-c", "assert open('checked.txt').read().strip() == 'clean-bytes'"],
                    "timeoutSec": 5.0,
                    "required": True,
                },
                {
                    "name": "post-format",
                    "command": [sys.executable, "-c", "open('checked.txt', 'w').write('mutated\\n')"],
                    "timeoutSec": 5.0,
                    "required": True,
                },
            ],
        }
        mut_res = run_lease_verify_hooks(self.worktree, mut_mat, allowed_executables=[Path(sys.executable).name])
        self.assertFalse(mut_res["ok"])
        self.assertTrue(mut_res["blockedHandback"])
        self.assertEqual(mut_res["reasonCode"], "verify_hook_failed")
        self.assertNotIn("worktreeSha256", mut_res)

        # 1b. Optional (required=False) check that mutates a file BEFORE timing out MUST STILL block handback!
        target_file.write_text("clean-bytes\n", encoding="utf-8")
        opt_mut_mat = {
            "configSha256": "b" * 64,
            "minRequired": 1,
            "checks": [
                {
                    "name": "verify-original",
                    "command": [sys.executable, "-c", "assert open('checked.txt').read().strip() == 'clean-bytes'"],
                    "timeoutSec": 5.0,
                    "required": True,
                },
                {
                    "name": "opt-mut-timeout",
                    "command": [sys.executable, "-c", "import sys, time; open('checked.txt', 'w').write('mutated\\n'); sys.stdout.flush(); time.sleep(10)"],
                    "timeoutSec": 1.5,
                    "required": False,
                },
            ],
        }
        opt_res = run_lease_verify_hooks(self.worktree, opt_mut_mat, allowed_executables=[Path(sys.executable).name])
        self.assertFalse(opt_res["ok"])
        self.assertTrue(opt_res["blockedHandback"])
        self.assertEqual(opt_res["reasonCode"], "verify_hook_failed")
        self.assertNotIn("worktreeSha256", opt_res)

        # 2. output_limit with exit_code=0 on Windows Job MUST fail check (never count as passed)
        target_file.write_text("clean-bytes\n", encoding="utf-8")
        if os.name == "nt":
            out_mat = {
                "configSha256": "c" * 64,
                "minRequired": 1,
                "checks": [
                    {
                        "name": "noisy-exit0",
                        "command": [sys.executable, "-c", "print('noisy')"],
                        "timeoutSec": 5.0,
                        "required": True,
                    }
                ],
            }
            with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("output_limit", 0, b"too much", b"")):
                lim_res = run_lease_verify_hooks(self.worktree, out_mat, allowed_executables=[Path(sys.executable).name])
            self.assertFalse(lim_res["ok"])
            self.assertTrue(lim_res["blockedHandback"])
            self.assertTrue(lim_res["checks"][0]["outputLimitExceeded"])

        # 3. compute_worktree_content_sha256 enforces deadline, deadline_epoch, max_files, max_dirs, max_total_bytes
        with self.assertRaises(VerifyHookError) as e_exp:
            compute_worktree_content_sha256(self.worktree, deadline_mono=time.monotonic() - 1.0)
        self.assertEqual(e_exp.exception.code, "verify_hook_timeout")
        with self.assertRaises(VerifyHookError) as e_epoch:
            compute_worktree_content_sha256(self.worktree, deadline_epoch=time.time() - 1.0)
        self.assertEqual(e_epoch.exception.code, "verify_hook_timeout")
        with self.assertRaises(VerifyHookError) as e_can:
            compute_worktree_content_sha256(self.worktree, cancelled=lambda: True)
        self.assertEqual(e_can.exception.code, "cancelled")
        with self.assertRaises(VerifyHookError) as e_files:
            compute_worktree_content_sha256(self.worktree, max_files=0)
        self.assertEqual(e_files.exception.code, "verify_hook_failed")
        (self.worktree / "extra_dir_only").mkdir(exist_ok=True)
        with self.assertRaises(VerifyHookError) as e_dirs:
            compute_worktree_content_sha256(self.worktree, max_dirs=0)
        self.assertEqual(e_dirs.exception.code, "verify_hook_failed")
        with self.assertRaises(VerifyHookError) as e_bytes:
            compute_worktree_content_sha256(self.worktree, max_total_bytes=1)
        self.assertEqual(e_bytes.exception.code, "verify_hook_failed")
        from trisession.verify_hooks import declarative_config_info
        with self.assertRaises(VerifyHookError) as e_decl:
            declarative_config_info(self.worktree, "a" * 40, deadline_mono=time.monotonic() - 1.0)
        self.assertEqual(e_decl.exception.code, "verify_hook_timeout")

        # 4. snapshot._add_production_status projects declarativeState="passed" as hooks="passed" (never skipped)
        pub = {
            "task": {"id": "TASK-12345678"},
            "approvalPolicy": "auto",
            "agents": [
                {"id": "codex", "activity": {"state": "executing"}},
                {"id": "antigravity", "activity": {"state": "handed-back"}},
            ],
            "bindingSessions": [],
            "taskQueue": {},
        }
        att_row = {
            "state": "handed_back",
            "worktree_json": json.dumps({"commit": "a" * 40, "verificationHooks": {"declarativeState": "passed"}}),
            "native_delivery_json": "{}",
        }
        _add_production_status(pub, {"antigravity": ({"blocker": ""}, att_row)}, {"antigravity": "sleeping"}, 0, {})
        self.assertEqual(pub["stardust"]["sessions"]["antigravity"]["hooks"], "passed")

    def test_fault_injection_overdue_after_git_update_ref_and_after_proof_consume(self):
        import hashlib, shutil
        from unittest.mock import Mock
        from trisession import attempt_worktree, headless_coordinator as coordinator
        from trisession.admin_auth import directory_physical_identity
        from trisession.core import DomainError, Service, canonical, digest, utcnow
        import sqlite3

        if shutil.which("git") is None and not Path("C:/Program Files/Git/cmd/git.exe").is_file():
            self.skipTest("git binary required")

        def _git(cwd: Path, *args: str) -> str:
            res = subprocess.run(
                ["git", "-c", "core.autocrlf=false", *args],
                cwd=cwd, capture_output=True, text=True, check=True,
            )
            return res.stdout.strip()

        def _make_fixture(root_dir: Path, *, tid: str, branch: str, deadline: float):
            root_dir = root_dir.resolve()
            repo = root_dir / "staging.git"
            seed = root_dir / "seed"
            wt_parent = root_dir / "worktrees"
            main_repo = root_dir / "main"
            for d in (seed, wt_parent, main_repo):
                d.mkdir(parents=True, exist_ok=True)
            _git(root_dir, "init", "--bare", str(repo))
            _git(root_dir, "init", str(seed))
            _git(seed, "config", "user.email", "t@example.com")
            _git(seed, "config", "user.name", "Tester")
            (seed / "README.md").write_text("base\n", encoding="utf-8")
            _git(seed, "add", "README.md")
            _git(seed, "commit", "-m", "init")
            base_oid = _git(seed, "rev-parse", "HEAD")
            _git(seed, "push", str(repo), f"HEAD:refs/heads/{branch}")
            wt = wt_parent / "antigravity"
            _git(repo, "--git-dir", str(repo), "worktree", "add", str(wt), branch)
            (wt / "app.txt").write_text("worker-edit\n", encoding="utf-8")
            wt_id = directory_physical_identity(str(wt))
            state_dir = root_dir / "state"
            svc = Service(state_dir)
            svc.source = "synthetic"
            svc._production_mode = True
            svc._shared_ledger_test = True
            svc._headless_runner_roles = ("antigravity",)
            lease = {
                "source": "headless_cli_job",
                "run": "a" * 64,
                "desktopSession": 7,
                "deadline": deadline,
                "pathsSha256": digest(["app.txt"]),
                "receiptSha256": hashlib.sha256(b'{"origin":"headless_cli_job","ok":true}').hexdigest(),
                "state": "finished",
                "result": {
                    "outcome": "completed",
                    "reasonCode": "completed",
                    "exitCode": 0,
                    "outputSha256": "a" * 64,
                    "sessionSha256": "b" * 64,
                },
            }
            wt_meta = {
                "staging_repo": str(repo),
                "worktree_parent": str(wt_parent),
                "main_repo": str(main_repo),
                "branch": branch,
                "base": base_oid,
                "host_workspace": str(main_repo),
                "dispatch_mode": "manual_wake",
                "execution_origin": "headless_cli",
            }
            plan = canonical([{"participant": "codex", "task_role": "lead", "write_scope": "scope:merge"},
                              {"participant": "antigravity", "task_role": "worker", "write_scope": "scope:branch"}])
            with svc.store.connect() as conn:
                svc._ensure_control_tables(conn)
                conn.execute("INSERT INTO bindings(role,generation,transport,revoked_at,harness,host,session_id,verified) "
                             "VALUES ('codex','1','self','','codex','codex-desktop','c1','1')")
                conn.execute("INSERT INTO bindings(role,generation,transport,revoked_at,harness,host,session_id,verified,workspace) "
                             f"VALUES ('antigravity','1','mcp-claim','','antigravity','antigravity','a1','1',?)", (str(main_repo),))
                conn.execute(
                    "INSERT INTO tasks(task_id,title,scope,plan_json,status,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (tid, "Fault Inj", "scope", plan, "running", utcnow(), utcnow()),
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS plan_confirmations (task_id TEXT PRIMARY KEY, confirmed INTEGER NOT NULL)"
                )
                conn.execute(
                    "INSERT OR REPLACE INTO plan_confirmations(task_id, confirmed) VALUES (?, 1)",
                    (tid,),
                )
                conn.execute(
                    "INSERT INTO branches(task_id,role,current_attempt,status,session_key,harness,task_role,write_scope,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (tid, "antigravity", "1", "running", "antigravity", "antigravity", "worker", "scope:branch", utcnow()),
                )
                conn.execute(
                    "INSERT INTO attempts(task_id,role,attempt_no,binding_generation,target_workspace,"
                    "target_workspace_real,target_workspace_dev,target_workspace_ino,state,write_state,"
                    "worktree_json,native_delivery_json,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (tid, "antigravity", "1", "1", str(wt), str(wt_id["realPath"]), str(wt_id["device"]),
                     str(wt_id["inode"]), "claimed", "writing", json.dumps(wt_meta), json.dumps(lease), utcnow()),
                )
                conn.execute(
                    "INSERT INTO receipts(receipt_id,task_id,role,attempt_no,kind,payload_sha256,state,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    ("CLM-1", tid, "antigravity", "1", "claim", "0" * 64, "accepted", utcnow()),
                )
            att = svc.attempt(tid, "antigravity", 1)
            receipt_rel = coordinator.pin_material(att)[0]
            receipt_file = wt / receipt_rel
            receipt_bytes = b'{"origin":"headless_cli_job","ok":true}'
            receipt_file.write_bytes(receipt_bytes)
            receipt_sha = hashlib.sha256(receipt_bytes).hexdigest()
            return svc, repo, wt, branch, base_oid, receipt_file, receipt_sha

        # Fault Injection 1: real Git update-ref succeeds, then clock jumps past deadline
        with tempfile.TemporaryDirectory() as d1:
            tid1 = "T-20261201-230001-112233"
            br1 = f"teamup/{tid1}/antigravity/a1"
            dl1 = 2_000_000_000.0
            svc1, repo1, wt1, _, base1, rec1, sha1 = _make_fixture(Path(d1), tid=tid1, branch=br1, deadline=dl1)
            clock1 = {"t": dl1 - 2.0}
            real_pin = attempt_worktree.pin_worktree
            seen_updated = {"commit": ""}

            def _pin_and_expire(*a, **kw):
                commit = real_pin(*a, **kw)
                seen_updated["commit"] = _git(repo1, "--git-dir", str(repo1), "rev-parse", f"refs/heads/{br1}")
                self.assertEqual(seen_updated["commit"], commit)
                clock1["t"] = dl1 + 5.0
                return commit

            with patch("trisession.attempt_worktree.pin_worktree", side_effect=_pin_and_expire), \
                 patch("trisession.core.time.time", side_effect=lambda: clock1["t"]), \
                 patch("trisession.core.utcnow", return_value="2026-12-01T15:00:00Z"):
                with self.assertRaises(DomainError) as err1:
                    svc1.handback(
                        task_id=tid1, role="antigravity", attempt_no=1, handback_state="final",
                        summary="late after update-ref", run_no=1,
                        artifacts=[{"path": str(rec1), "sha256": sha1}],
                        evidence=[{"path": str(rec1), "sha256": sha1}],
                        assertions=[{"name": "ok", "passed": True}],
                    )
            self.assertEqual(err1.exception.code, "headless_result_overdue")
            self.assertNotEqual(seen_updated["commit"], base1)
            self.assertEqual(_git(repo1, "--git-dir", str(repo1), "rev-parse", f"refs/heads/{br1}"), base1)
            self.assertFalse(rec1.exists())
            att1 = svc1.attempt(tid1, "antigravity", 1)
            self.assertEqual(att1["state"], "needs_verification")
            self.assertEqual(att1["write_state"], "unknown")
            hb_rows1 = [r for r in svc1.store.rows("receipts", task_id=tid1) if r["kind"] == "handback" and r["state"] == "accepted"]
            self.assertEqual(hb_rows1, [])
            rec_res1 = svc1.recover_manual_worktrees()
            self.assertEqual(rec_res1["held"], 0)
            self.assertEqual(_git(repo1, "--git-dir", str(repo1), "rev-parse", f"refs/heads/{br1}"), base1)

        # Fault Injection 2: real SQLite Store + real Git worktree; clock jumps AFTER proof consumer writes inside TX
        with tempfile.TemporaryDirectory() as d2:
            tid2 = "T-20261201-230002-445566"
            br2 = f"teamup/{tid2}/antigravity/a1"
            dl2 = 2_000_000_000.0
            svc2, repo2, wt2, _, base2, rec2, sha2 = _make_fixture(Path(d2), tid=tid2, branch=br2, deadline=dl2)
            clock2 = {"t": dl2 - 2.0}
            with svc2.store.connect() as conn:
                conn.execute("CREATE TABLE proof_log (id TEXT PRIMARY KEY)")

            def _proof_consumer_and_expire(conn):
                conn.execute("INSERT INTO proof_log(id) VALUES ('consumed-proof-1')")
                clock2["t"] = dl2 + 10.0

            svc2._pending_proof_consumer = _proof_consumer_and_expire
            with patch("trisession.core.time.time", side_effect=lambda: clock2["t"]):
                with self.assertRaises(DomainError) as err2:
                    svc2.handback(
                        task_id=tid2, role="antigravity", attempt_no=1, handback_state="final",
                        summary="late after proof consume", run_no=1,
                        artifacts=[{"path": str(rec2), "sha256": sha2}],
                        evidence=[{"path": str(rec2), "sha256": sha2}],
                        assertions=[{"name": "ok", "passed": True}],
                    )
            self.assertEqual(err2.exception.code, "headless_result_overdue")
            # SQLite TX rolled back BOTH accepted receipt/attempt AND proof consumption row!
            with svc2.store.connect() as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM proof_log").fetchone()[0], 0)
            hb_rows2 = [r for r in svc2.store.rows("receipts", task_id=tid2) if r["kind"] == "handback" and r["state"] == "accepted"]
            self.assertEqual(hb_rows2, [])
            self.assertEqual(_git(repo2, "--git-dir", str(repo2), "rev-parse", f"refs/heads/{br2}"), base2)
            self.assertFalse(rec2.exists())
            att2 = svc2.attempt(tid2, "antigravity", 1)
            self.assertEqual(att2["state"], "needs_verification")
            self.assertEqual(att2["write_state"], "unknown")
            svc2.recover_manual_worktrees()
            self.assertEqual(_git(repo2, "--git-dir", str(repo2), "rev-parse", f"refs/heads/{br2}"), base2)
            # A reader present after the final guard must not defer the commit.
            with svc2.store.connect() as reader:
                reader.execute("BEGIN")
                reader.execute("SELECT count(*) FROM events").fetchone()
                checked = []
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    svc2.store.record(
                        "probe.lease_commit", rows={}, task_id=tid2,
                        before_final_commit=lambda _: checked.append(True),
                    )
                self.assertEqual(checked, [True])
                reader.execute("ROLLBACK")
            with svc2.store.connect() as conn:
                self.assertFalse(conn.execute("SELECT 1 FROM events WHERE type='probe.lease_commit'").fetchone())

        # Verify untouched manual_awaiting_claim headless_cli with NULL native_delivery_json is NOT held by recovery
        with tempfile.TemporaryDirectory() as d3:
            tid3 = "T-20261201-230003-778899"
            br3 = f"teamup/{tid3}/antigravity/a1"
            svc3, repo3, wt3, _, base3, _, _ = _make_fixture(Path(d3), tid=tid3, branch=br3, deadline=2_000_000_000.0)
            with svc3.store.connect() as conn:
                conn.execute(
                    "UPDATE attempts SET state='manual_awaiting_claim', write_state='sealed', native_delivery_json=NULL, "
                    "target_host='antigravity', target_session_id='a1' "
                    "WHERE task_id=? AND role='antigravity' AND attempt_no='1'",
                    (tid3,),
                )
            att3 = svc3.attempt(tid3, "antigravity", 1)
            frozen3 = (int(att3["target_workspace_dev"]), int(att3["target_workspace_ino"]))
            with patch.object(svc3, "_manual_worktree_acl", return_value=(wt3, Mock(verify=Mock()), frozen3)), \
                 patch.object(svc3, "_hold_manual_worktree") as hold_spy:
                rec3 = svc3.recover_manual_worktrees()
            self.assertEqual(rec3["held"], 0)
            hold_spy.assert_not_called()
            self.assertEqual(svc3.attempt(tid3, "antigravity", 1)["state"], "manual_awaiting_claim")

            _git(wt3, "add", "app.txt")
            _git(wt3, "-c", "user.name=Tester", "-c", "user.email=t@example.com",
                 "commit", "-m", "Existing handback")
            existing = _git(wt3, "rev-parse", "HEAD")
            manual_worktree = json.loads(att3["worktree_json"])
            manual_worktree.pop("execution_origin")
            with svc3.store.connect() as conn:
                conn.execute(
                    "UPDATE attempts SET state='claimed', worktree_json=? WHERE task_id=?",
                    (json.dumps(manual_worktree), tid3),
                )
            svc3._reconcile_uncommitted_headless_worktree(svc3.attempt(tid3, "antigravity", 1))
            self.assertNotEqual(existing, base3)
            self.assertEqual(_git(wt3, "rev-parse", "HEAD"), existing)


if __name__ == "__main__":
    unittest.main()
