"""Verify that publisher decisions use the same successful WinTrust state."""
import ctypes as ct
from contextlib import ExitStack
import os
from pathlib import Path, PureWindowsPath
import tempfile
import unittest
from unittest.mock import Mock, patch

from trisession import cli_authenticode as auth


class CliAuthenticodeTests(unittest.TestCase):
    def test_verify_states_close_and_must_match_the_selected_signature(self):
        path = PureWindowsPath(r"C:\fixture\cli.exe")
        allowed = next(iter(auth._PUBLISHERS["kimicode"]))
        other = next(iter(auth._PUBLISHERS["codex"]))
        cases = (
            ([(0, 0, allowed)], True, [1]),
            ([(1, 0, allowed)], False, []),       # A positive nonzero LONG is failure.
            ([(0, 1, allowed)], False, []),       # A different signature was verified.
            ([(0, 0, other), (0, 1, allowed)], True, [1, 2]),
            ([(0, 0, other), (1, 1, allowed)], False, [1]),
            ([(0, 0, allowed + ", 1.2.3=unregistered")], False, [1]),
        )
        for signatures, accepted, states in cases:
            with self.subTest(signatures=signatures), ExitStack() as stack:
                api = Mock()
                api.open_root.return_value = 42
                def final_path(handle, output, size, flags):
                    self.assertEqual(handle, 123)
                    output.value = "\\\\?\\" + str(path)
                    return len(output.value)
                api.final_path.side_effect = final_path
                closed = []
                def verify(hwnd, action, raw):
                    data = ct.cast(raw, ct.POINTER(auth._TrustData)).contents
                    settings = data.settings.contents
                    if data.action == 2:
                        closed.append(data.state)
                        return 0
                    self.assertEqual(data.file.contents.file, 123)
                    self.assertEqual(data.file.contents.path, str(path))
                    self.assertEqual((data.ui, data.choice, data.action), (2, 1, 1))
                    data.state = settings.index + 1
                    settings.secondary_count = len(signatures) - 1
                    status, settings.verified_index, _ = signatures[settings.index]
                    return status
                api.verify.side_effect = verify
                stack.enter_context(patch.object(auth.os, "name", "nt"))
                stack.enter_context(patch.object(auth, "_api", return_value=api))
                subject = stack.enter_context(patch.object(auth, "_verified_subject",
                    side_effect=lambda _api, state, _store: signatures[state - 1][2]))
                if accepted:
                    self.assertEqual(auth.verify_cli_publisher("kimicode", path, 123), auth._PUBLISHERS["kimicode"][allowed])
                else:
                    with self.assertRaises(ValueError):
                        auth.verify_cli_publisher("kimicode", path, 123)
                self.assertEqual([call.args[1] for call in subject.call_args_list], states)
                self.assertEqual(closed, list(range(1, len(signatures) + 1)))
                api.close_store.assert_called_once_with(42, 0)

    def test_machine_root_rejects_self_signed_leaf_or_user_only_root(self):
        raw = ct.create_string_buffer(b"fixture certificate bytes")
        context = auth._CertContext(der=ct.addressof(raw), length=len(raw))
        root = auth._ProviderCert(cert=ct.pointer(context))
        leaf = auth._ProviderCert(cert=ct.pointer(context))
        chain = auth._Signer(count=2)
        api = Mock()
        api.cert.side_effect = lambda signer, index: ct.pointer(root if index else leaf)
        api.find_root.return_value = None  # WVT succeeded using a root absent from the machine ROOT store.
        self.assertFalse(auth._machine_anchored(api, ct.pointer(chain), 42))
        api.find_root.return_value = ct.pointer(context)
        self.assertTrue(auth._machine_anchored(api, ct.pointer(chain), 42))
        api.free_cert.assert_called_once()
        leaf.self_signed = 1
        self.assertFalse(auth._machine_anchored(api, ct.pointer(chain), 42))
        chain.count = 1
        self.assertFalse(auth._machine_anchored(api, ct.pointer(chain), 42))

    def test_invalid_platform_handle_or_role(self):
        with patch.object(auth.os, "name", "posix"), self.assertRaisesRegex(ValueError, "signature_invalid"):
            auth.verify_cli_publisher("codex", PureWindowsPath("C:/tool.exe"), 1)
        for role, handle in (("unregistered", 1), ("codex", 0), ("codex", -1), ("codex", ct.c_void_p(-1).value)):
            with self.subTest(role=role, handle=handle), self.assertRaisesRegex(ValueError, "signature_invalid"):
                auth.verify_cli_publisher(role, PureWindowsPath("C:/tool.exe"), handle)

    def test_ambiguous_primary_or_user_only_timestamp_chain_is_denied(self):
        primary, tsa = ct.pointer(auth._Signer(counter_count=1)), ct.pointer(auth._Signer())
        api = Mock()
        api.signer.side_effect = lambda provider, index, counter, n: tsa if counter or index == 1 else primary
        self.assertIsNone(auth._verified_subject(api, 1, 42))
        api.signer.side_effect = lambda provider, index, counter, n: None if index else tsa if counter else primary
        with patch.object(auth, "_machine_anchored", side_effect=[True, False]) as anchors:
            self.assertIsNone(auth._verified_subject(api, 1, 42))
            self.assertEqual(anchors.call_count, 2)

    @unittest.skipUnless(os.name == "nt", "Windows file handles and WinTrust")
    def test_unsigned_file_and_handle_path_mismatch(self):
        import msvcrt
        with tempfile.TemporaryDirectory() as name:
            path = Path(name).resolve() / "unsigned.exe"
            path.write_bytes(b"unsigned fixture")
            with path.open("rb") as stream:
                handle = msvcrt.get_osfhandle(stream.fileno())
                for target in (path, path.with_name("different.exe")):
                    with self.subTest(target=target), self.assertRaisesRegex(ValueError, "signature_invalid"):
                        auth.verify_cli_publisher("codex", target, handle)
