"""Run with temporary branches and a disposable Git staging repository."""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trisession.attempt_worktree import (  # noqa: E402
    _git_binary,
    create_worktree,
    pin_worktree,
    pinned_file_sha256,
    validate_worktree,
)
from trisession import headless_coordinator
from trisession.core import DomainError, Service, digest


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

    def test_headless_cache_files_stay_untracked_and_unauthorized_source_still_blocks(self) -> None:
        self.branch = "teamup/T-test/dsh/a1"
        (self.source / "tracked.pyc").write_bytes(b"committed fixture\n")
        self.git(self.source, "add", "-f", "tracked.pyc")
        self.git(self.source, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                 "commit", "-qm", "track a bytecode-shaped fixture")
        base = self.git(self.source, "rev-parse", "HEAD")
        self.git(self.source, "push", "-q", str(self.repo), "HEAD:refs/heads/baseline")
        create_worktree(self.repo, self.tree, self.branch, base)
        source_status = self.git(self.source, "status", "--porcelain")
        source_metadata = self.git(self.source, "worktree", "list", "--porcelain")

        fixture_cache = {
            "__pycache__/runner.cpython-312.pyc": b"bytecode",
            "top-level.pyo": b"optimized",
            ".pytest_cache/.gitignore": b"*\n",
            ".pytest_cache/CACHEDIR.TAG": b"cache marker",
            ".pytest_cache/README.md": b"pytest cache directory",
            ".pytest_cache/v/cache/nodeids": b"[]",
            "tools/.mypy_cache/3.12/pkg/test.data.json": b"{}",
            "tools/.mypy_cache/3.12/cache.0.db-wal": b"mypy cache",
            "tools/.ruff_cache/0.17.4/765432100": b"ruff cache",
        }
        for path, data in fixture_cache.items():
            file = self.tree / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
        self.assertFalse((self.tree / ".gitignore").exists())
        self.assertFalse((self.source / ".gitignore").exists())

        check_scope = Service(self.parent / "ledger")
        with patch.object(check_scope, "plan", return_value=[{"participant": "dsh", "exclusive_paths": ["src"]}]):
            service = Mock()
            service._check_exclusive_paths = check_scope._check_exclusive_paths
            worktree = {"staging_repo": str(self.repo), "branch": self.branch, "base": base,
                        "execution_origin": "headless_cli"}
            attempt = {"task_id": "T-test", "role": "dsh", "attempt_no": "1",
                       "state": "claimed", "worktree_json": json.dumps(worktree)}
            service.attempt.return_value = attempt
            service._worktree_validate.return_value = worktree
            service._manual_worktree_acl.return_value = (self.tree, Mock(), (1, 2))
            service._attempt_receipt.return_value = {"receipt_id": "fixture-claim"}
            lease = {"source": "headless_cli_job", "run": "a" * 64}
            result = {"outcome": "completed", "reasonCode": "completed", "exitCode": 0,
                      "outputSha256": "a" * 64, "sessionSha256": "b" * 64}

            with self.assertRaises(DomainError) as no_changes:
                headless_coordinator._finish(service, Mock(), Mock(), attempt, lease, result)
            self.assertEqual(no_changes.exception.code, "headless_no_project_changes")

            def assert_scope_blocked() -> None:
                with self.assertRaises(DomainError) as blocked:
                    headless_coordinator._finish(service, Mock(), Mock(), attempt, lease, result)
                self.assertEqual(blocked.exception.code, "exclusive_path_violation")
                self.assertEqual(service._hold_manual_worktree.call_args.kwargs["reason_code"],
                                 "headless_write_scope_mismatch")
                self.assertEqual(self.git(self.repo, "rev-parse", f"refs/heads/{self.branch}"), base)

            outside = self.tree / ".pytest_cache" / "v" / "cache" / "ordinary.py"
            outside.write_bytes(b"print('real source')\n")
            self.git(self.tree, "check-ignore", "--", outside.relative_to(self.tree).as_posix())
            assert_scope_blocked()
            outside.unlink()
            tracked_bytecode = self.tree / "tracked.pyc"
            tracked_bytecode.write_bytes(b"changed tracked file")
            assert_scope_blocked()
            tracked_bytecode.write_bytes((self.source / "tracked.pyc").read_bytes())

            output = self.tree / "src" / "新模块.py"
            output.parent.mkdir()
            output.write_bytes(b"result = 1\n")
            changed_path = output.relative_to(self.tree).as_posix()

            def submit(_service, _runtime, _server, completed, sealed, tool, args):
                self.assertEqual(tool, "trisession_submit_result")
                receipt, paths_sha = headless_coordinator.pin_material(completed)
                self.assertEqual(sealed["changedPaths"], [changed_path])
                self.assertEqual(paths_sha, digest([changed_path]))
                self.assertEqual(args["artifacts"][0]["path"], str(self.tree / receipt))

                def verify(_commit, changed):
                    self.assertEqual(set(changed), {receipt, changed_path})

                pin_worktree(self.repo, self.tree, self.branch, base, verify=verify, broker_receipt=receipt)
                return {"state": "handed_back", "receiptId": "fixture-handback"}

            with patch.object(headless_coordinator, "_run_tool", side_effect=submit):
                response = headless_coordinator._finish(service, Mock(), Mock(), attempt, lease, result)
            self.assertEqual(response["state"], "handed_back")
        commit = self.git(self.repo, "rev-parse", f"refs/heads/{self.branch}")
        self.assertEqual(pinned_file_sha256(self.repo, commit, changed_path), sha256(output.read_bytes()).hexdigest())
        self.assertEqual(set(self.git(self.repo, "ls-tree", "-r", "--name-only", commit).splitlines()) & fixture_cache.keys(),
                         set())
        self.assertEqual(self.git(self.source, "status", "--porcelain"), source_status)
        self.assertEqual(self.git(self.source, "worktree", "list", "--porcelain"), source_metadata)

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
