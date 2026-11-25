from pathlib import Path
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


if __name__ == "__main__":
    unittest.main()
