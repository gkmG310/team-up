"""No installed CLI is executed by these guard tests."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from trisession import cli_trust
REAL_EXPECTED_PATH = cli_trust._expected_path


def sha(data):
    return hashlib.sha256(data).hexdigest()


@contextmanager
def hold(path):
    with path.open('rb') as stream:
        yield stream, 100


class CliTrustTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.exe = self.root / 'DeepSeek Harness.exe'
        self.exe.write_bytes(b'original')
        self.asar = self.root / 'resources/app.asar'
        self.asar.parent.mkdir()
        self.asar.write_bytes(b'old-asar')
        self.pin = {'path': str(self.exe), 'sha256': sha(b'original'),
                    'asarSha256': sha(b'old-asar'), 'version': '1'}
        expected = patch.object(cli_trust, '_expected_path', return_value=self.exe)
        handles = patch.object(cli_trust, '_hold_file', side_effect=hold)
        expected.start(); handles.start()
        self.addCleanup(expected.stop); self.addCleanup(handles.stop)

    @unittest.skipUnless(os.name == "nt", "Windows DACL inspection")
    def test_windowsapps_users_callback_grants_only_read_and_execute(self):
        import ctypes
        import struct

        auth = cli_trust.admin_auth

        def sid(*parts):
            return bytes((1, len(parts))) + bytes((0, 0, 0, 0, 0, 5)) + struct.pack("<" + "I" * len(parts), *parts)

        owner = ctypes.create_string_buffer(sid(18))
        cases = (
            ("valid", 9, 0, 0x001200A9, sid(32, 545), True, False, auth._MODIFY_RIGHTS, True),
            ("write", 9, 0, 0x001200AB, sid(32, 545), True, False, auth._MODIFY_RIGHTS, False),
            ("delete child", 9, 0, 0x001200E9, sid(32, 545), True, False, auth._MODIFY_RIGHTS, False),
            ("other SID", 9, 0, 0x001200A9, sid(11), True, False, auth._MODIFY_RIGHTS, False),
            ("inheritable", 9, 2, 0x001200A9, sid(32, 545), True, False, auth._MODIFY_RIGHTS, False),
            ("unknown ACE", 11, 0, 0x001200A9, sid(32, 545), True, False, auth._MODIFY_RIGHTS, False),
            ("standard protected paths", 9, 0, 0x001200A9, sid(32, 545), False, False, auth._MODIFY_RIGHTS, False),
            ("exact trust", 9, 0, 0x001200A9, sid(32, 545), True, True, auth._MODIFY_RIGHTS, False),
            ("private", 9, 0, 0x001200A9, sid(32, 545), True, False, auth._MODIFY_RIGHTS | auth._READ_RIGHTS, False),
        )
        for label, ace_type, flags, mask, trustee, allow_callback, exact, denied, expected in cases:
            with self.subTest(label=label):
                ace = struct.pack("<BBHI", ace_type, flags, 8 + len(trustee), mask) + trustee
                dacl = ctypes.create_string_buffer(struct.pack("<BBHHH", 4, 0, 8 + len(ace), 1, 0) + ace)

                def query(_path, _object, _requested, owner_ptr, _group, dacl_ptr, _sacl, _descriptor):
                    owner_ptr._obj.value = ctypes.addressof(owner)
                    dacl_ptr._obj.value = ctypes.addressof(dacl)
                    return 0

                with patch.object(auth._ADVAPI32, "GetNamedSecurityInfoW", side_effect=query):
                    self.assertEqual(auth._path_access_is_protected(
                        self.root, {"S-1-5-18"}, denied, include_inherited_targets=True,
                        exact_trust=exact, allow_users_read_execute_callback=allow_callback,
                    ), expected)

    def test_exact_pin_and_lifetime(self):
        with cli_trust.verified_cli('dsh', self.pin) as identity:
            self.assertEqual(identity['path'], self.exe)
            self.assertEqual(identity['trust_mode'], 'pinned_sha256')
            self.assertEqual(identity['version'], '1')
            self.assertEqual(identity['dependencies']['asarSha256']['sha256'], sha(b'old-asar'))
            self.assertEqual(identity['pin_digest'], cli_trust._digest(self.pin))

    def test_changed_binary_requires_exact_role_publisher(self):
        self.exe.write_bytes(b'new')
        with patch('trisession.cli_authenticode.verify_cli_publisher', side_effect=ValueError('publisher_mismatch')):
            with self.assertRaisesRegex(ValueError, 'publisher_mismatch'):
                with cli_trust.verified_cli('dsh', self.pin):
                    pass
        with patch('trisession.cli_authenticode.verify_cli_publisher', return_value='official'):
            with cli_trust.verified_cli('dsh', self.pin) as identity:
                self.assertEqual(identity['trust_mode'], 'authenticode_publisher')
                self.assertEqual(identity['sha256'], sha(b'new'))
                self.assertEqual(identity['version'], '')

    def test_changed_asar_requires_repin_unless_signed_upgrade_is_protected(self):
        self.asar.write_bytes(b'new-asar')
        with self.assertRaisesRegex(ValueError, 'repin_required'):
            with cli_trust.verified_cli('dsh', self.pin):
                pass
        self.exe.write_bytes(b'new')
        with patch('trisession.cli_authenticode.verify_cli_publisher', return_value='official'):
            with patch.object(cli_trust, '_protected_dependency', return_value=False):
                with self.assertRaisesRegex(ValueError, 'repin_required'):
                    with cli_trust.verified_cli('dsh', self.pin):
                        pass
            with patch.object(cli_trust, '_protected_dependency', return_value=True):
                with cli_trust.verified_cli('dsh', self.pin) as identity:
                    self.assertEqual(identity["trust_mode"], "authenticode_publisher")
                    self.assertEqual(identity["dependencies"]["asarSha256"]["sha256"], sha(b'new-asar'))

    def test_repin_inspection_hashes_exact_files_and_no_unverified_publisher_is_accepted(self):
        self.asar.write_bytes(b'candidate-asar')
        with patch('trisession.cli_authenticode.verify_cli_publisher', return_value='official') as publisher:
            with cli_trust.inspect_repin_candidate('dsh', self.pin) as identity:
                self.assertEqual(identity["publisher"], "official")
                self.assertEqual(identity["pin"]["version"], "unprobed")
                self.assertEqual(identity["files"]["asarSha256"], {
                    "path": str(self.asar),
                    "sha256": sha(b'candidate-asar'),
                    "device": str(self.asar.stat().st_dev),
                    "inode": str(self.asar.stat().st_ino),
                })
            publisher.assert_called_once_with('dsh', self.exe, 100)
        with (patch('trisession.cli_authenticode.verify_cli_publisher', side_effect=ValueError('publisher_mismatch')),
              self.assertRaisesRegex(ValueError, 'publisher_mismatch')):
            with cli_trust.inspect_repin_candidate('dsh', self.pin):
                self.fail('unverified publisher')

    def test_hardlink_and_missing_dependency_reject(self):
        import os
        os.link(self.asar, self.root / 'hardlink')
        with self.assertRaisesRegex(ValueError, 'cli_untrusted_path'):
            with cli_trust.verified_cli('dsh', self.pin):
                pass
        (self.root / 'hardlink').unlink()
        self.asar.unlink()
        with self.assertRaises((OSError, ValueError)):
            with cli_trust.verified_cli('dsh', self.pin):
                pass

    def test_zcode_both_pinned_dependencies_and_mismatch(self):
        exe = self.root / 'ZCode.exe'
        exe.write_bytes(b'exe')
        entry = self.root / 'resources/glm/zcode.cjs'
        builtin = self.root / 'resources/config/provider/zcode-builtin.json'
        entry.parent.mkdir(parents=True); builtin.parent.mkdir(parents=True)
        entry.write_bytes(b'entry'); builtin.write_bytes(b'builtin')
        pin = {'path': str(exe), 'sha256': sha(b'exe'), 'entrySha256': sha(b'entry'),
               'providerSha256': sha(b'builtin'), 'version': '1'}
        with patch.object(cli_trust, '_expected_path', return_value=exe):
            with cli_trust.verified_cli('zcode', pin, allow_opt_in=True) as identity:
                self.assertEqual(set(identity['dependencies']), {'entrySha256', 'providerSha256'})
            builtin.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'repin_required'):
                with cli_trust.verified_cli('zcode', pin, allow_opt_in=True):
                    pass

    def test_role_and_opt_in_are_not_widened(self):
        home = self.root
        for role, path, opted in (
            ('kimicode', home / '.kimi-code/bin/not-kimi.exe', False),
            ('opencode', home / '.opencode/bin/opencode.exe', False),
            ('unknown', self.exe, True),
        ):
            with self.subTest(role=role), self.assertRaisesRegex(ValueError, 'cli_untrusted_path'):
                REAL_EXPECTED_PATH(role, {'path': str(path)}, home, opted)

    def test_root_proof_is_protected_and_bound_to_deployment_volume_and_file(self):
        root = self.root / 'WindowsApps'
        root.mkdir()
        st = root.lstat()
        volume = st.st_dev & 0xFFFFFFFF
        nt_root = r'\Device\Volume1\Program Files\WindowsApps'
        proof = {'schema': 'teamup.windowsapps-root.v2', 'root': str(root), 'publicDir': str(self.root),
                 'coordinatorSha256': '1' * 64, 'device': str(st.st_dev),
                 'fileIndex': str(st.st_ino), 'ntRoot': nt_root, 'volume': volume}
        record = self.root / 'windowsapps-root.json'
        record.write_text(json.dumps(proof), encoding='utf-8')
        with (patch.object(cli_trust, '_root_stat', return_value=st),
              patch.object(cli_trust, '_descriptor_digest', return_value='1' * 64),
              patch.object(cli_trust.admin_auth, 'verify_protected_path', return_value=True)):
            cli_trust._read_windowsapps_proof(self.root, root, nt_root, volume)
            for mutation in ({'fileIndex': '0'}, {'device': '0'}, {'publicDir': str(root)},
                             {'coordinatorSha256': '2' * 64}, {'volume': float(volume)},
                             {'ntRoot': r'\Device\Other'}):
                record.write_text(json.dumps({**proof, **mutation}), encoding='utf-8')
                with self.subTest(mutation=mutation), self.assertRaises(PermissionError):
                    cli_trust._read_windowsapps_proof(self.root, root, nt_root, volume)
            record.write_text(json.dumps(proof), encoding='utf-8')
            with patch.object(cli_trust.admin_auth, 'verify_protected_path', return_value=False):
                with self.assertRaises(PermissionError):
                    cli_trust._read_windowsapps_proof(self.root, root, nt_root, volume)

    def test_locked_kernel_path_and_volume_must_both_match(self):
        expected = r'\Device\HarddiskVolume3\Program Files\WindowsApps\pkg'
        with (patch.object(cli_trust.cc_switch_engine, '_win32_verify_open_handle', return_value=str(self.root)),
              patch.object(cli_trust, '_nt_final_path', return_value=expected) as final,
              patch.object(cli_trust, '_kernel_file_identity', return_value=(777, 452))):
            cli_trust._require_kernel_path(100, self.root, expected, is_dir=True)
            cli_trust._require_same_volume(100, 777)
            final.return_value = expected + '-redirected'
            with self.assertRaises(PermissionError):
                cli_trust._require_kernel_path(100, self.root, expected, is_dir=True)
            with self.assertRaises(PermissionError):
                cli_trust._require_same_volume(100, 778)

    def test_only_high_publishes_an_atomically_replaced_proof(self):
        program_files = self.root / "Program Files"
        root = program_files / "WindowsApps"
        root.mkdir(parents=True)
        st = root.lstat()
        volume = st.st_dev & 0xFFFFFFFF
        nt_path = r"\Device\HarddiskVolume3\Program Files"
        token = SimpleNamespace(identity_complete=True, source="windows_process_token", elevated=True,
                                is_admin=True, integrity_level="High", ui_access=False)
        owners = []

        @contextmanager
        def directory_handle(path):
            yield 100 if path == program_files else 101

        with (
            patch.object(cli_trust, "_program_files", return_value=program_files),
            patch.object(cli_trust, "_descriptor_digest", return_value="1" * 64),
            patch.object(cli_trust, "_root_stat", return_value=st),
            patch.object(cli_trust, "_kernel_file_identity", return_value=(volume, st.st_ino)),
            patch.object(cli_trust, "_nt_final_path", return_value=nt_path),
            patch.object(cli_trust, "_require_kernel_path") as check_path,
            patch.object(cli_trust.admin_auth, "get_current_windows_token_identity", return_value=token),
            patch.object(cli_trust.admin_auth, "_path_access_is_protected", return_value=True) as acl,
            patch.object(cli_trust.admin_auth, "verify_protected_path", return_value=True),
            patch.object(cli_trust.cc_switch_engine, "_pinned_open_dir", side_effect=directory_handle),
        ):
            result = cli_trust.publish_windowsapps_proof(self.root, set_owner=owners.append)
            self.assertEqual(result, self.root / "windowsapps-root.json")
            self.assertEqual(json.loads(result.read_text(encoding="utf-8"))["ntRoot"], nt_path + r"\WindowsApps")
            self.assertEqual(check_path.call_count, 2)
            self.assertEqual(len(owners), 1)
            self.assertFalse(owners[0].exists())
            original = result.read_bytes()
            acl.return_value = False
            with self.assertRaises(PermissionError):
                cli_trust.publish_windowsapps_proof(self.root, set_owner=owners.append)
            self.assertEqual(result.read_bytes(), original)
            token.elevated = False
            with self.assertRaises(PermissionError):
                cli_trust.publish_windowsapps_proof(self.root, set_owner=owners.append)

    @unittest.skipUnless(os.name == "nt", "AppX registration uses Windows PowerShell")
    def test_codex_selects_highest_official_store_package_and_rejects_sideloads(self):
        package = "OpenAI.Codex_{}_x64__2p2nqsd0c76g0"

        def row(version, **override):
            name = package.format(version)
            return {
                "PackageFullName": name,
                "InstallLocation": str(self.root / "WindowsApps" / name),
                "Family": "OpenAI.Codex_2p2nqsd0c76g0",
                "Signature": "Store",
                "Status": "Ok",
                "Development": False,
                **override,
            }

        good = row("26.1123.13983.0")
        bad = [row("99.99.99.99", Development=True), row("98.98.98.98", Signature="Developer"),
               row("97.97.97.97", Family="OpenAI.Codex_wrong_signer"),
               row("96.96.96.96", InstallLocation=str(self.root / "Downloads"))]
        with (
            patch.object(cli_trust, "_program_files", return_value=self.root),
            patch.object(cli_trust.subprocess, "run") as appx,
        ):
            appx.return_value.stdout = json.dumps([row("26.1122.1.0"), good, *bad]).encode()
            self.assertEqual(cli_trust._registered_codex(), Path(good["InstallLocation"]) / "app/resources/codex.exe")
            for entries in (bad, [good, good]):
                appx.return_value.stdout = json.dumps(entries).encode()
                with self.subTest(entries=entries), self.assertRaisesRegex(ValueError, "cli_untrusted_path"):
                    cli_trust._registered_codex()

    def test_codex_signature_receives_the_same_held_store_file(self):
        codex = self.exe.with_name("codex.exe")
        codex.write_bytes(b'known-codex')
        with (
            patch.object(cli_trust, "_expected_path", return_value=codex),
            patch.object(cli_trust, "_hold_registered_codex", return_value=hold(codex)) as locked,
            patch("trisession.cli_authenticode.verify_cli_publisher", return_value="OpenAI") as signer,
        ):
            pin = {"path": str(codex), "sha256": sha(b'known-codex'), "version": "1"}
            with cli_trust.verified_cli("codex", pin, public_dir=self.root) as identity:
                self.assertEqual(identity["trust_mode"], "pinned_sha256")
                self.assertEqual(identity["publisher"], "OpenAI")
            locked.assert_called_once_with(codex, self.root)
            signer.assert_called_once_with("codex", codex, 100)
