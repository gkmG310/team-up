"""Exercise allowlisted project checks against sealed Git candidate commits."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from trisession.attempt_worktree import _git_binary, create_worktree, pin_worktree
from trisession.verify_hooks import VerifyHookError, verify_handback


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


if __name__ == "__main__":
    unittest.main()
