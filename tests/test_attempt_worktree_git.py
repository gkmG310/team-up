"""Run with temporary branches and a disposable Git staging repository."""
from __future__ import annotations

from hashlib import sha256
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trisession.attempt_worktree import (  # noqa: E402
    _git_binary,
    create_worktree,
    pin_worktree,
    pinned_file_sha256,
    validate_worktree,
)


class AttemptWorktreeGitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="Team up 测试 ")
        self.addCleanup(self.tmp.cleanup)
        self.parent = Path(self.tmp.name).resolve()
        self.source = self.parent / "main"
        self.repo = self.parent / "staging.git"
        self.tree = self.parent / "a2 隔离工作区"
        self.branch = "teamup/T-test/dsh/a2"
        self.git(self.parent, "init", "-q", str(self.source))
        self.git(self.parent, "init", "--bare", "-q", str(self.repo))
        (self.source / "tracked.txt").write_bytes(b"base\n")
        self.git(self.source, "add", "tracked.txt")
        self.git(self.source, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                 "commit", "-qm", "base")
        self.base = self.git(self.source, "rev-parse", "HEAD")
        self.git(self.source, "push", "-q", str(self.repo), "HEAD:refs/heads/baseline")

    @staticmethod
    def git(cwd: Path, *args: str) -> str:
        result = subprocess.run([_git_binary(), *args], cwd=cwd, capture_output=True, check=True)
        return result.stdout.decode("utf-8").strip()

    def test_exact_commit_provenance_and_idempotency(self) -> None:
        create_worktree(self.repo, self.tree, self.branch, self.base)
        output = self.tree / "结果.txt"
        output.write_bytes(b"changed\n")
        commit = pin_worktree(self.repo, self.tree, self.branch, self.base)
        self.assertNotEqual(commit, self.base)
        self.assertEqual(pin_worktree(self.repo, self.tree, self.branch, self.base), commit)
        self.assertEqual(pinned_file_sha256(self.repo, commit, output.name), sha256(b"changed\n").hexdigest())
        self.assertEqual(self.git(self.source, "rev-parse", "HEAD"), self.base)
        self.assertFalse((self.source / output.name).exists())
        with self.assertRaises(ValueError):
            pinned_file_sha256(self.repo, commit, "../main/tracked.txt")
        self.git(self.repo, "update-ref", f"refs/heads/{self.branch}", self.base)
        with self.assertRaisesRegex(ValueError, "pinned object"):
            validate_worktree(self.repo, self.tree, self.branch, self.base, commit=commit)

    def test_ignored_broker_receipt_has_exact_fixed_diff(self) -> None:
        create_worktree(self.repo, self.tree, self.branch, self.base)
        (self.tree / ".gitignore").write_bytes(b"*.json\n")
        (self.tree / "tracked.txt").write_bytes(b"changed\n")
        receipt = "teamup-headless-" + "a" * 20 + ".json"
        (self.tree / receipt).write_bytes(b'{"origin":"headless_cli_job"}\n')
        (self.tree / "ignored-private-output.json").write_bytes(b"exclude\n")

        def verify(commit, changes):
            self.assertEqual(set(changes), {".gitignore", "tracked.txt", receipt})
            self.assertEqual(pinned_file_sha256(self.repo, commit, receipt), sha256(
                (self.tree / receipt).read_bytes()).hexdigest())

        pin_worktree(self.repo, self.tree, self.branch, self.base, verify=verify, broker_receipt=receipt)
        with self.assertRaisesRegex(ValueError, "invalid broker receipt"):
            pin_worktree(self.repo, self.tree, self.branch, self.base, broker_receipt="../protected.json")

    def test_pointer_replacement_and_hardlink_stopped(self) -> None:
        create_worktree(self.repo, self.tree, self.branch, self.base)
        pointer = self.tree / ".git"
        original = pointer.read_bytes()
        pointer.chmod(stat.S_IWRITE)
        pointer.unlink()
        pointer.write_text(f"gitdir: {self.source / '.git'}\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "metadata points outside"):
            pin_worktree(self.repo, self.tree, self.branch, self.base)
        pointer.write_bytes(original)
        os.link(self.source / "tracked.txt", self.tree / "hardlink.txt")
        with self.assertRaisesRegex(ValueError, "invalid worktree file"):
            pin_worktree(self.repo, self.tree, self.branch, self.base)
        self.assertEqual(self.git(self.repo, "rev-parse", f"refs/heads/{self.branch}"), self.base)

    def test_existing_directory_and_other_repository_rejected(self) -> None:
        self.tree.mkdir()
        with self.assertRaisesRegex(ValueError, "allocation already exists"):
            create_worktree(self.repo, self.tree, self.branch, self.base)
        with self.assertRaisesRegex(ValueError, "must be bare|missing worktree path"):
            create_worktree(self.source / ".git", self.tree, self.branch, self.base)
        with self.assertRaisesRegex(ValueError, "invalid attempt worktree branch"):
            create_worktree(self.repo, self.tree, "baseline", self.base)

    def test_process_environment_and_external_repository_config_are_rejected_or_ignored(self) -> None:
        env = {"GIT_DIR": str(self.source / ".git"), "GIT_WORK_TREE": str(self.source),
               "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.bare", "GIT_CONFIG_VALUE_0": "false"}
        with patch.dict(os.environ, env):
            create_worktree(self.repo, self.tree, self.branch, self.base)
            commit = pin_worktree(self.repo, self.tree, self.branch, self.base)
        self.assertEqual(self.git(self.source, "rev-parse", "HEAD"), self.base)
        self.git(self.repo, "config", "include.path", "unexpected.conf")
        with self.assertRaisesRegex(ValueError, "external configuration"):
            validate_worktree(self.repo, self.tree, self.branch, self.base, commit=commit)


if __name__ == "__main__":
    unittest.main()
