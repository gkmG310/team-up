"""Unit tests for admin-anchored HKLM ProtectedDataRoot migration support (V2.5.4)."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from trisession import admin_auth, project_repository, upgrade_engine, zcode_profile_upgrade
from scripts import desktop_supervisor


class TestProtectedDataRoot(unittest.TestCase):
    def test_defaults_to_program_data_when_hklm_unset(self) -> None:
        with mock.patch.object(admin_auth, "_read_raw_configured_protected_data_root", return_value=None):
            self.assertEqual(admin_auth.protected_data_root(), Path("C:/ProgramData"))
            self.assertEqual(admin_auth.allowed_protected_data_roots(), (Path("C:/ProgramData"),))
            self.assertTrue(admin_auth.is_allowed_protected_data_root(Path("C:/ProgramData")))
            self.assertFalse(admin_auth.is_allowed_protected_data_root(Path("D:/TeamUpData")))

    def test_valid_hklm_root_accepted_alongside_program_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom = Path(tmp) / "TeamUpData"
            custom.mkdir()
            norm_custom = os.path.abspath(custom)
            fake_info = {
                "exists": True,
                "isDir": True,
                "isReparse": False,
                "reparseAncestors": [],
                "realPath": norm_custom,
            }
            with (
                mock.patch.object(admin_auth, "_read_raw_configured_protected_data_root", return_value=norm_custom),
                mock.patch.object(admin_auth, "_is_ntfs_volume", return_value=True),
                mock.patch.object(admin_auth, "verify_protected_path", return_value=True),
                mock.patch.object(admin_auth, "read_path_security_info", return_value=fake_info),
            ):
                self.assertEqual(admin_auth.protected_data_root(), Path(norm_custom))
                roots = admin_auth.allowed_protected_data_roots()
                self.assertEqual(len(roots), 2)
                self.assertEqual(roots[0], Path(norm_custom))
                self.assertEqual(roots[1], Path("C:/ProgramData"))
                self.assertTrue(admin_auth.is_allowed_protected_data_root(custom))
                # Traversal and relative paths rejected
                self.assertFalse(admin_auth.is_allowed_protected_data_root(custom / ".." / "TeamUpData"))
                self.assertFalse(admin_auth.is_allowed_protected_data_root(Path("TeamUpData")))
                self.assertFalse(admin_auth.is_allowed_protected_data_root(Path(r"\\server\share\TeamUpData")))

    def test_fails_closed_when_acl_or_ntfs_or_reparse_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom = Path(tmp) / "TeamUpData"
            custom.mkdir()
            norm_custom = os.path.abspath(custom)
            # Untrusted ACL (e.g., D:\ root still grants Authenticated Users Modify)
            with (
                mock.patch.object(admin_auth, "_read_raw_configured_protected_data_root", return_value=norm_custom),
                mock.patch.object(admin_auth, "_is_ntfs_volume", return_value=True),
                mock.patch.object(admin_auth, "verify_protected_path", return_value=False),
            ):
                self.assertEqual(admin_auth.protected_data_root(), Path("C:/ProgramData"))
                self.assertEqual(admin_auth.allowed_protected_data_roots(), (Path("C:/ProgramData"),))

            # Non-NTFS volume (e.g., exFAT/FAT32)
            with (
                mock.patch.object(admin_auth, "_read_raw_configured_protected_data_root", return_value=norm_custom),
                mock.patch.object(admin_auth, "_is_ntfs_volume", return_value=False),
                mock.patch.object(admin_auth, "verify_protected_path", return_value=True),
            ):
                self.assertEqual(admin_auth.protected_data_root(), Path("C:/ProgramData"))

            # Reparse point rejected by is_allowed_protected_data_root
            reparse_info = {
                "exists": True,
                "isDir": True,
                "isReparse": True,
                "reparseAncestors": [],
                "realPath": norm_custom,
            }
            with (
                mock.patch.object(admin_auth, "_read_raw_configured_protected_data_root", return_value=norm_custom),
                mock.patch.object(admin_auth, "_is_ntfs_volume", return_value=True),
                mock.patch.object(admin_auth, "verify_protected_path", return_value=True),
                mock.patch.object(admin_auth, "read_path_security_info", return_value=reparse_info),
            ):
                self.assertFalse(admin_auth.is_allowed_protected_data_root(custom))

    def test_registry_parser_rejects_expand_sz_bare_drive_and_traversal(self) -> None:
        if os.name != "nt" or admin_auth.winreg is None:
            self.skipTest("Windows registry test only")
        bad_cases = [
            (r"D:\TeamUpData", admin_auth.winreg.REG_EXPAND_SZ),
            (r"D:\\", admin_auth.winreg.REG_SZ),
            (r"D:", admin_auth.winreg.REG_SZ),
            (r"\\server\share\TeamUpData", admin_auth.winreg.REG_SZ),
            (r"D:\foo\..\TeamUpData", admin_auth.winreg.REG_SZ),
            (r"D:\TeamUpData/Sub", admin_auth.winreg.REG_SZ),
            (r"D:\TeamUpData:stream", admin_auth.winreg.REG_SZ),
            ("", admin_auth.winreg.REG_SZ),
        ]
        for val, reg_type in bad_cases:
            fake_ctx = mock.MagicMock()
            fake_ctx.__enter__.return_value = object()
            with (
                mock.patch.object(admin_auth.winreg, "OpenKey", return_value=fake_ctx),
                mock.patch.object(admin_auth.winreg, "QueryValueEx", return_value=(val, reg_type)),
            ):
                self.assertIsNone(
                    admin_auth._read_raw_configured_protected_data_root(),
                    f"Expected rejection for {(val, reg_type)!r}",
                )

    def test_env_programdata_spoofing_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            evil = Path(tmp) / "EvilProgramData"
            evil.mkdir()
            with (
                mock.patch.dict(os.environ, {"ProgramData": str(evil)}),
                mock.patch.object(admin_auth, "_read_raw_configured_protected_data_root", return_value=None),
            ):
                self.assertEqual(admin_auth.protected_data_root(), Path("C:/ProgramData"))
                self.assertFalse(admin_auth.is_allowed_protected_data_root(evil))

    def test_project_repository_blocks_configured_d_data_root(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows path policy test only")
        with (
            mock.patch.object(admin_auth, "allowed_protected_data_roots", return_value=(Path("D:/TeamUpData"), Path("C:/ProgramData"))),
            mock.patch.object(admin_auth, "_read_raw_configured_protected_data_root", return_value=r"D:\TeamUpData"),
        ):
            with self.assertRaises(project_repository.ProjectRepositoryError):
                project_repository._external_path(r"D:\TeamUpData")
            with self.assertRaises(project_repository.ProjectRepositoryError):
                project_repository._external_path(r"D:\TeamUpData\TeamUpR9SixProd-a81b029f\worktree-main")
            # ProgramData env-var spoofing must NOT downgrade D:\TeamUpData exclusion to teamup*-only
            with mock.patch.dict(os.environ, {"ProgramData": r"D:\TeamUpData"}):
                with self.assertRaises(project_repository.ProjectRepositoryError):
                    project_repository._external_path(r"D:\TeamUpData\other-folder")
            # Normal D-drive workspace still allowed
            self.assertEqual(project_repository._external_path(r"D:\demo-workspace"), Path(r"D:\demo-workspace"))

    def test_upgrade_engine_default_journal_uses_protected_data_root(self) -> None:
        with mock.patch.object(admin_auth, "protected_data_root", return_value=Path(r"D:\TeamUpData")):
            self.assertEqual(
                upgrade_engine.default_journal_path(),
                Path(r"D:\TeamUpData\TeamUpR9SixUpgrade\teamup-upgrade-journal.json"),
            )
        self.assertEqual(
            upgrade_engine.default_journal_path(r"E:\Custom"),
            Path(r"E:\Custom\TeamUpR9SixUpgrade\teamup-upgrade-journal.json"),
        )

    def test_zcode_profile_upgrade_scans_multiple_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_c = Path(tmp) / "c_data"
            root_d = Path(tmp) / "d_data"
            old_ret = root_c / "TeamUpR9SixProd-11111111-retired" / "zcode-profile"
            new_ret = root_d / "TeamUpR9SixProd-22222222-retired" / "zcode-profile"
            old_ret.mkdir(parents=True)
            new_ret.mkdir(parents=True)
            old_status = old_ret / "host-credentials-status.json"
            new_status = new_ret / "host-credentials-status.json"
            old_status.write_text("{}", encoding="utf-8")
            new_status.write_text("{}", encoding="utf-8")
            os.utime(old_status, (1000, 1000))
            os.utime(new_status, (2000, 2000))

            seen = []

            def fake_read_pair(root: Path, desktop_sid: str):
                seen.append(root.name)
                if root.name == "TeamUpR9SixProd-22222222-retired":
                    return (b"cfg-d", b"st-d")
                return (b"cfg-c", b"st-c")

            with mock.patch.object(zcode_profile_upgrade, "_read_pair", side_effect=fake_read_pair):
                pair = zcode_profile_upgrade.newest_verified_pair((root_d, root_c), "S-1-5-21-1-2-3-500")
            self.assertEqual(pair, (b"cfg-d", b"st-d"))
            self.assertEqual(seen, ["TeamUpR9SixProd-22222222-retired"])

    def test_desktop_supervisor_accepts_allowed_d_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_root = Path(tmp) / "TeamUpData"
            prod = data_root / "TeamUpR9SixProd-abcdef12"
            prod.mkdir(parents=True)
            with mock.patch.object(
                desktop_supervisor,
                "is_allowed_protected_data_root",
                side_effect=lambda p: os.path.normcase(os.path.abspath(p)) == os.path.normcase(os.path.abspath(data_root)),
            ):
                full, tag = desktop_supervisor._validate_production_root(str(prod))
                self.assertEqual(tag, "abcdef12")
                self.assertEqual(os.path.normcase(str(full)), os.path.normcase(os.path.abspath(prod)))
            with mock.patch.object(desktop_supervisor, "is_allowed_protected_data_root", return_value=False):
                with self.assertRaises(ValueError):
                    desktop_supervisor._validate_production_root(str(prod))


if __name__ == "__main__":
    unittest.main()
