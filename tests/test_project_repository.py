"""External project baseline binding in disposable Git repositories."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from trisession.attempt_worktree import _git_binary, create_worktree
from trisession.project_repository import (
    ProjectRepositoryError, import_project_repository, inspect_deployment_repository, inspect_project_repository,
)


class ProjectRepositoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "business"
        self.staging = self.root / "staging.git"

    @staticmethod
    def git(cwd, *args, check=True):
        return subprocess.run(
            [_git_binary(), "-c", "user.name=Test", "-c", "user.email=user@localhost",
             "-c", "commit.gpgSign=false", *args],
            cwd=cwd, capture_output=True, check=check, timeout=30,
        )

    def seed(self, fmt="sha1"):
        self.git(self.root, "init", "--template=", "--initial-branch=main",
                 f"--object-format={fmt}", str(self.repo))
        (self.repo / "original.txt").write_bytes(b"original\n")
        self.git(self.repo, "add", "original.txt")
        self.git(self.repo, "commit", "-qm", "approved baseline")
        return self.git(self.repo, "rev-parse", "HEAD").stdout.decode().strip()

    def test_linked_packed_objects_are_pinned_without_importing_other_branches(self):
        base = self.seed()
        # index-pack writes temporary and content-addressed names below the
        # per-project staging root. Those paths can exceed Windows MAX_PATH.
        namespace = self.root / "TeamUpR9SixProd-deadbeef" / "projects" / ("a" * 48)
        namespace.mkdir(parents=True)
        self.staging = namespace / "staging.git"
        self.git(self.repo, "switch", "-qc", "unapproved")
        (self.repo / "unrelated.txt").write_bytes(b"unapproved business material\n")
        self.git(self.repo, "add", "unrelated.txt")
        self.git(self.repo, "commit", "-qm", "unrelated")
        unrelated = self.git(self.repo, "rev-parse", "HEAD").stdout.decode().strip()
        linked = self.root / "linked"
        self.git(self.repo, "worktree", "add", "-q", str(linked), "main")
        self.git(self.repo, "gc", "--quiet")
        self.git(self.repo, "pack-refs", "--all")
        # An option consumed by a source-side fetch/checkout must never be used.
        # An external transport/config can be present in a legitimate repository.
        self.git(self.repo, "config", "uploadpack.packObjectsHook", "unusable-program")
        tracked_paths = [self.repo / ".git"/"config", linked / ".git", linked / "original.txt"]
        before = {p: p.read_bytes() for p in tracked_paths}
        worktrees = self.git(self.repo, "worktree", "list", "--porcelain").stdout
        workspace, head = inspect_project_repository(str(linked))
        self.assertEqual((workspace, head), (str(linked), base))
        import_project_repository(workspace, base, self.staging, scratch_parent=namespace.parent)
        self.assertEqual(self.git(self.staging, "rev-parse", "refs/heads/pilot-base").stdout.strip(), base.encode())
        self.assertNotEqual(self.git(self.staging, "cat-file", "-e", unrelated, check=False).returncode, 0)
        create_worktree(self.staging, self.root / "worker", "teamup/T-demo/dsh/a1", base)
        self.assertEqual((self.root / "worker" / "original.txt").read_bytes(), b"original\n")
        self.assertEqual(worktrees, self.git(self.repo, "worktree", "list", "--porcelain").stdout)
        self.assertEqual(before, {p: p.read_bytes() for p in tracked_paths})
        self.assertFalse(list(self.root.glob(".project-import-*")))

    def test_sha256_and_changed_head_rejected_before_an_existing_pin_is_updated(self):
        old = self.seed("sha256")
        workspace, head = inspect_project_repository(str(self.repo))
        self.assertEqual(len(head), 64)
        import_project_repository(workspace, head, self.staging)
        self.git(self.repo, "commit", "--allow-empty", "-qm", "new version")
        with self.assertRaisesRegex(ProjectRepositoryError, "^worktree_base_mismatch$"):
            import_project_repository(workspace, old, self.staging)
        self.assertEqual(self.git(self.staging, "rev-parse", "refs/heads/pilot-base").stdout.strip(), old.encode())
        _, new = inspect_project_repository(str(self.repo))
        import_project_repository(workspace, new, self.staging)
        self.assertEqual(self.git(self.staging, "rev-parse", "refs/heads/pilot-base").stdout.strip(), new.encode())

    def test_dry_run_checks_actual_object_type_and_content_hash(self):
        base = self.seed()
        workspace = str(self.repo)
        ref = self.repo / ".git" / "refs" / "heads" / "main"
        blob = self.git(self.repo, "rev-parse", "HEAD:original.txt").stdout.decode().strip()
        fake = "f" * 40
        for oid in (blob, fake):
            ref.write_text(oid + "\n", encoding="ascii")
            with self.subTest(oid=oid), self.assertRaisesRegex(ProjectRepositoryError, "^project_repo_invalid$"):
                inspect_project_repository(workspace)
        objects = self.repo / ".git" / "objects"
        (objects / fake[:2]).mkdir(exist_ok=True)
        (objects / fake[:2] / fake[2:]).write_bytes((objects / base[:2] / base[2:]).read_bytes())
        with self.assertRaisesRegex(ProjectRepositoryError, "^project_repo_invalid$"):
            inspect_project_repository(workspace)
        ref.write_text(base + "\n", encoding="ascii")
        (objects / fake[:2] / fake[2:]).unlink()
        self.git(self.repo, "gc", "--quiet")
        ref.write_text(blob + "\n", encoding="ascii")
        with self.assertRaisesRegex(ProjectRepositoryError, "^project_repo_invalid$"):
            inspect_project_repository(workspace)


    def test_invalid_paths_empty_head_and_forged_link_registration(self):
        for path in ("", "..", str(self.root), str(self.root / "missing"), r"\\server\share", r"\\?\C:\Windows"):
            with self.subTest(path=path), self.assertRaises(ProjectRepositoryError):
                inspect_project_repository(path)
        if os.name == "nt":
            for name in (r"C:\ProgramData\TeamUpR9SixProd-deadbeef", r"C:\Windows", r"C:\Program Files"):
                with self.subTest(path=name), self.assertRaisesRegex(ProjectRepositoryError, "^project_repo_invalid$"):
                    inspect_project_repository(name)
        empty = self.root / "empty"
        self.git(self.root, "init", "--template=", str(empty))
        with self.assertRaisesRegex(ProjectRepositoryError, "^project_repo_invalid$"):
            inspect_project_repository(str(empty))
        self.seed()
        linked = self.root / "valid"
        self.git(self.repo, "worktree", "add", "-b", "linked", str(linked), "HEAD")
        impostor = self.root / "forged"
        impostor.mkdir()
        (impostor / ".git").write_bytes((linked / ".git").read_bytes())
        with self.assertRaisesRegex(ProjectRepositoryError, "^project_repo_invalid$"):
            inspect_project_repository(str(impostor))

    def test_junction_or_symbolic_link_rejected_at_root_and_git_object_path(self):
        head = self.seed()
        objects = self.repo / ".git" / "objects"
        moved = self.root / "relocated"
        objects.rename(moved)
        for alias, directory in ((objects, moved), (self.root / "alias", self.repo)):
            if os.name == "nt":
                subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                                "New-Item -ItemType Junction -Path $env:TEST_JUNCTION -Target $env:TEST_TARGET | Out-Null"],
                               env={**os.environ, "TEST_JUNCTION": str(alias), "TEST_TARGET": str(directory)},
                               timeout=30, check=True)
            else:
                alias.symlink_to(directory, target_is_directory=True)
            self.addCleanup(lambda p=alias: os.rmdir(p) if os.name == "nt" else p.unlink())
        with self.assertRaises(ProjectRepositoryError):
            inspect_project_repository(str(self.root / "alias"))
        with self.assertRaises(ProjectRepositoryError):
            import_project_repository(str(self.repo), head, self.staging)
        self.assertFalse(self.staging.exists())

    def test_missing_approved_objects_cannot_be_taken_from_alternates(self):
        head = self.seed()
        objects = self.repo / ".git" / "objects"
        old_objects = self.root / "external-objects"
        objects.rename(old_objects)
        (objects / "info").mkdir(parents=True)
        (objects / "info" / "alternates").write_text(str(old_objects)+"\n")
        with self.assertRaisesRegex(ProjectRepositoryError, "^project_repo_invalid$"):
            import_project_repository(str(self.repo), head, self.staging)
        self.assertFalse(self.staging.exists())
        self.assertFalse(list(self.root.glob(".project-import-*")))

    def test_packed_production_probe_requires_registered_protected_scratch(self):
        base = self.seed()
        deployment = {"attempt_worktree": {"staging_repo": str(self.staging)}, "service_sid": "S-1-5-21-123"}
        self.assertEqual(inspect_deployment_repository(deployment, str(self.repo))[1], base)
        self.git(self.repo, "gc", "--quiet")
        projects = self.root / "projects"
        projects.mkdir()
        with patch("trisession.worktree_acl._check_ntfs") as filesystem, \
                patch("trisession.admin_auth.verify_protected_path", return_value=False) as acl:
            with self.assertRaisesRegex(ProjectRepositoryError, "^project_repo_scratch_untrusted$"):
                inspect_deployment_repository(deployment, str(self.repo))
            filesystem.assert_called_once_with(projects)
            acl.assert_called_once_with(projects, service_sid=deployment["service_sid"], private=True)
        self.assertEqual(list(projects.iterdir()), [])

    def test_object_budget_refuses_import_without_staging_residue(self):
        base = self.seed()
        with patch("trisession.project_repository._MAX_OBJECT_BYTES", 1):
            with self.assertRaisesRegex(ProjectRepositoryError, "^project_repo_import_limit$"):
                import_project_repository(str(self.repo), base, self.staging)
        self.assertFalse(self.staging.exists())
        self.assertFalse(list(self.root.glob(".project-import-*")))
