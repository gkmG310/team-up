from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.kimiwork_pilot import git
from scripts.six_host_shared_pilot import import_project_baseline
from trisession.attempt_worktree import _safe_tree


class ProjectBaselineTests(unittest.TestCase):
    def test_import_preserves_the_pinned_commit_and_ignores_uncommitted_content(self):
        with tempfile.TemporaryDirectory(prefix="teamup-project-") as directory:
            root = Path(directory)
            source, main, staging = (root / name for name in ("source", "main", "staging.git"))
            for path in (source, main, staging):
                path.mkdir()
            git(source, "init", "--quiet", "--template=")
            tracked = source / "app.py"
            tracked.write_bytes(b"def answer():\n    return 42\n")
            git(source, "add", "--", "app.py")
            git(source, "-c", "user.name=Team up fixture", "-c", "user.email=test@localhost",
                "commit", "--quiet", "-m", "project baseline")
            pin = git(source, "rev-parse", "HEAD")
            tracked.write_bytes(b"unapproved worktree change\n")
            (source / "untracked.txt").write_bytes(b"untracked\n")
            bundle = root / "project.bundle"
            git(source, "bundle", "create", str(bundle), "HEAD")
            import_project_baseline(main, staging, bundle, pin)
            self.assertEqual(git(main, "rev-parse", "HEAD"), pin)
            self.assertEqual(git(staging, "rev-parse", "refs/heads/pilot-base"), pin)
            self.assertEqual((main / "app.py").read_bytes(), b"def answer():\n    return 42\n")
            self.assertFalse((main / "untracked.txt").exists())
            self.assertEqual(tracked.read_bytes(), b"unapproved worktree change\n")
            with self.assertRaises(FileExistsError):
                import_project_baseline(main, staging, bundle, pin)

    def test_windows_tree_rejects_collisions_links_and_gitlinks(self):
        blob = b"100644 blob " + b"a" * 40 + b"\t"
        for tree in (blob + b"Parent/a\0" + blob + b"parent/b\0",
                     blob + b"file\0" + blob + b"FILE/file\0",
                     b"120000 blob " + b"a" * 40 + b"\tsymbolic\0",
                     b"160000 commit " + b"a" * 40 + b"\tmodule\0"):
            with self.subTest(tree=tree), patch("trisession.attempt_worktree._git", return_value=tree), \
                 patch("trisession.attempt_worktree.os.name", "nt"), self.assertRaises(ValueError):
                _safe_tree(Path.cwd(), "a" * 40)
