from contextlib import contextmanager
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from trisession import worktree_acl as acl


class WorktreeAclTests(unittest.TestCase):
    def setUp(self):
        self.desktop = "S-1-5-21-1-2-3-1000"
        self.acl = acl.WindowsWorktreeAcl("S-1-5-19", self.desktop)

    def test_desktop_cannot_also_be_trusted_coordinator(self):
        for sid in ("S-1-5-19", "S-1-5-32-544", "S-1-5-18"):
            with self.subTest(sid=sid), self.assertRaises(ValueError):
                acl.WindowsWorktreeAcl("S-1-5-19", sid)

    def test_active_root_allows_file_creation_but_cannot_delete_git_pointer_via_parent(self):
        for directory, root, writable in ((True, True, True), (False, False, False)):
            with self.subTest(root=root), patch.object(acl, "_set_acl") as write, patch.object(
                    acl, "_read_acl", side_effect=lambda _: (
                        acl._ADMINS, True, sorted(write.call_args.args[1]))):
                self.acl._apply_open(1, directory, writable=writable, root=root)
                entries = write.call_args.args[1]
                direct = next(rights for sid, rights, flags in entries if sid == self.desktop and flags == 0)
                self.assertEqual(bool(direct & 2), root)  # FILE_ADD_FILE or FILE_WRITE_DATA
                self.assertEqual(direct & (0x40 | acl._DELETE | acl._WRITE_DAC), 0)
                self.assertIn((acl._OWNER_RIGHTS, acl._READ_CONTROL, 3 if directory else 0), entries)
                if root:
                    self.assertIn((self.desktop, direct | acl._DELETE, 11), entries)

    def test_readback_rejects_inexact_acl(self):
        with patch.object(acl, "_set_acl"), patch.object(
                acl, "_read_acl", return_value=(acl._ADMINS, True, [])):
            with self.assertRaisesRegex(PermissionError, "readback_mismatch"):
                self.acl._apply_open(1, True, writable=True, root=True)

    def test_seal_can_conservatively_reject_open_writer_after_revocation(self):
        path = Path("fixture")
        with patch.object(self.acl, "_prepare"), patch.object(self.acl, "_walk_apply") as apply:
            def open_writer(_):
                apply.assert_called_once_with(path, writable=False, root=True)
                raise PermissionError("writer fixture")

            with patch.object(self.acl, "_check_no_writers", side_effect=open_writer):
                with self.assertRaisesRegex(PermissionError, "writer"):
                    self.acl.seal(path, require_no_write_handles=True)


    @unittest.skipUnless(os.name == "nt", "Windows file identifiers")
    def test_native_handle_identity_matches_frozen_stat_on_windows(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            info = path.stat()
            with acl._open(path, access=acl._READ_CONTROL) as (handle, directory):
                self.assertTrue(directory)
                acl._assert_handle_identity(handle, (info.st_dev, info.st_ino), path)
                with self.assertRaisesRegex(PermissionError, "root_identity_changed"):
                    acl._assert_handle_identity(handle, (info.st_dev, info.st_ino + 1), path)

    def test_seal_and_activate_verify_handle_before_any_acl_write(self):
        path = Path("fixture")

        @contextmanager
        def open_directory(*_args, **_kwargs):
            yield 1, True

        with patch.object(self.acl, "_prepare"), patch.object(acl, "_open", open_directory), patch.object(
                acl, "_assert_handle_identity", side_effect=PermissionError("identity changed")), patch.object(
                acl, "_set_acl") as write:
            with self.assertRaisesRegex(PermissionError, "identity changed"):
                self.acl.seal(path, require_no_write_handles=True, expected_root=(10, 20))
            with self.assertRaisesRegex(PermissionError, "identity changed"):
                self.acl.activate(path, expected_root=(10, 20))
            write.assert_not_called()

    def test_active_inspection_accepts_inherited_child_but_rejects_explicit_drift(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            nested = root / "worker"
            nested.mkdir()
            leaf = nested / "output.txt"
            leaf.touch()
            pointer = root / ".git"
            pointer.touch()

            @contextmanager
            def open_read(path, *, access):
                self.assertEqual(acl._READ_CONTROL, access)
                yield path, path.is_dir()

            def read(path):
                writable = path != pointer
                expected = self.acl._expected_entries(path.is_dir(), writable=writable, root=path == root)
                if path in (nested, leaf):
                    inherited = [(sid, rights, flags | 0x10) for sid, rights, flags in expected]
                    if path == leaf and drift:
                        inherited.append((self.desktop, acl._WRITE_DAC, 0))
                    return self.desktop, False, inherited
                return acl._ADMINS, True, expected

            with patch.object(self.acl, "_prepare"), patch.object(acl, "_open", open_read), patch.object(
                    acl, "_assert_handle_identity") as identity, patch.object(acl, "_read_acl", side_effect=read), patch.object(
                    acl, "_set_acl") as write:
                drift = False
                self.acl.verify(root, writable=True, expected_root=(10, 20))
                identity.assert_called_once_with(root, (10, 20), root)
                drift = True
                with self.assertRaisesRegex(PermissionError, "readback_mismatch"):
                    self.acl.verify(root, writable=True, expected_root=(10, 20))
                write.assert_not_called()


if __name__ == "__main__":
    unittest.main()
