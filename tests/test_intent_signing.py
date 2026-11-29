from __future__ import annotations

import ctypes
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from trisession.intent_signing import (
    EnrolledReceiptSigner, EphemeralReceiptSigner, _assert_machine_key_permissions, verify_receipt,
)
from trisession.admin_auth import AdminTokenContext, _ADVAPI32, _K32, get_current_windows_token_identity
from trisession.kimiwork_intents import Binding, IntentLedger, receipt_bytes


class IntentSigningTests(unittest.TestCase):
    def test_shared_acceptor_name_is_limited_to_codex_and_fixed_tag(self):
        values = {'expected_service_sid': 'S-1-5-21-1-2-3-1001', 'expected_public_key_hex': 'a'*128,
                  'machine_key': True}
        name = 'teamup-codex-acceptor-1234abcd'
        self.assertEqual(EnrolledReceiptSigner(name, endpoint_id='codex', **values).key_name, name)
        for endpoint, candidate in [('kimiwork', name), ('codex', name + '-extra'),
                                    ('codex', 'teamup-codex-acceptor-ABCDEF12')]:
            with self.assertRaises(ValueError):
                EnrolledReceiptSigner(candidate, endpoint_id=endpoint, **values)

    @unittest.skipUnless(os.name == "nt", "requires Windows CNG")
    def test_exact_receipt_bytes_verify_after_ephemeral_key_closes(self):
        payload = '{"decision":"executed","tool":"领取"}'.encode("utf-8")
        with EphemeralReceiptSigner() as signer:
            key = signer.public_key_hex
            signature = signer.sign(payload)
            self.assertEqual(len(key), 128)
            self.assertEqual(len(signature), 128)
        self.assertTrue(verify_receipt(key, payload, signature))
        self.assertFalse(verify_receipt(key, payload + b"\n", signature))
        changed = bytes([bytes.fromhex(signature)[0] ^ 1]).hex() + signature[2:]
        self.assertFalse(verify_receipt(key, payload, changed))
        with self.assertRaises(RuntimeError):
            signer.sign(payload)

    @unittest.skipUnless(os.name == "nt", "requires Windows CNG")
    def test_independent_signer_and_nested_enter(self):
        payload = b'{"intent_id":"a","decision":"denied"}'
        with EphemeralReceiptSigner() as left, EphemeralReceiptSigner() as right:
            self.assertNotEqual(left.public_key_hex, right.public_key_hex)
            self.assertFalse(verify_receipt(right.public_key_hex, payload, left.sign(payload)))
            with self.assertRaises(RuntimeError):
                left.__enter__()
            self.assertTrue(verify_receipt(left.public_key_hex, payload, left.sign(payload)))
            with self.assertRaises(TypeError):
                left.sign("not bytes")

    @unittest.skipUnless(os.name == "nt", "requires Windows CNG")
    def test_contract_signed_terminal_readback(self):
        with tempfile.TemporaryDirectory(prefix="kimiwork-cng-") as raw, EphemeralReceiptSigner() as signer:
            ledger = IntentLedger(Path(raw) / "contract.sqlite", sign=signer.sign,
                                  resolve_attempt=lambda *_: 1,
                                  execute=lambda *_: {"claim_receipt": "CLM-" + "a" * 20},
                                  clock=lambda: 1000)
            binding = Binding("kimiwork", 1, "a" * 64)
            ledger.register_binding(binding)
            tool = "trisession_claim_task"
            args = {"taskId": "SYNTHETIC-001"}
            ledger.record_pre(binding, "native-1", tool, args, completed_at=999, deadline=1005)
            staged = ledger.receive("kimiwork", tool, args)
            ticket = ledger.record_post(binding, "native-1", tool, args, json.dumps(staged),
                                        completed_at=1000, deadline=1005)
            ledger.decide(ticket["intent_id"], ticket["nonce"], ticket["displayed_digest"], approve=True)
            envelope = ledger.read_result(binding, staged["intent_id"])
            payload = envelope["receipt"]
            self.assertEqual("executed", payload["decision"])
            self.assertTrue(verify_receipt(signer.public_key_hex, receipt_bytes(payload), envelope["signature"]))
            self.assertFalse(verify_receipt(signer.public_key_hex,
                                            receipt_bytes({**payload, "attempt_id": 2}), envelope["signature"]))

    @unittest.skipUnless(os.name == "nt", "requires Windows CNG")
    def test_enrolled_missing_native_key_fails_without_provisioning(self):
        token = get_current_windows_token_identity()
        if not token.identity_complete or not token.user_sid.startswith("S-1-5-21-"):
            self.skipTest("fixture process needs a Windows user account")
        key = EnrolledReceiptSigner("teamup-kimiwork-receipt-" + uuid4().hex,
                                    expected_service_sid=token.user_sid, expected_public_key_hex="a" * 128)
        with self.assertRaisesRegex(OSError, "open enrolled receipt key"):
            with key:
                self.fail("unexpectedly opened a non-existent key")
        with self.assertRaises(RuntimeError):
            key.sign(b"closed")

    @unittest.skipUnless(os.name == "nt", "requires Windows CNG")
    def test_enrolled_refuses_wrong_account_before_opening_provider(self):
        sid = "S-1-5-21-1-2-3-1000"
        key = EnrolledReceiptSigner("teamup-kimiwork-receipt-fixture",
                                    expected_service_sid=sid, expected_public_key_hex="a" * 128)
        with patch("trisession.intent_signing.get_current_windows_token_identity", return_value=SimpleNamespace(
                identity_complete=True, user_sid=sid + "1")), patch(
                "trisession.intent_signing._configure_key_storage") as provider:
            with self.assertRaises(PermissionError), key:
                self.fail("wrong account reached signer")
            provider.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "requires Windows CNG")
    def test_production_machine_key_opens_only_for_matching_session_zero_worker(self):
        sid = "S-1-5-21-1-2-3-1000"
        token = AdminTokenContext(sid, True, False, "High", "windows_process_token",
                                  identity_complete=True, session_id=0, ui_access=False)
        enrollment = {"expected_service_sid": sid, "expected_public_key_hex": "a" * 128, "machine_key": True}
        name = "teamup-kimiwork-receipt-fixture"
        for production, current, passes in (
            (True, token, True),
            (True, replace(token, session_id=1), False),
            (True, replace(token, is_admin=True, admin_group_present=True), False),
            (False, token, False),
        ):
            with self.subTest(production=production, current=current), \
                 patch("trisession.intent_signing.get_current_windows_token_identity", return_value=current), \
                 patch("trisession.intent_signing._configure_key_storage", side_effect=OSError("fixture CNG")) as provider:
                signer = EnrolledReceiptSigner(name, production_service=production, **enrollment)
                if passes:
                    with self.assertRaisesRegex(OSError, "fixture CNG"), signer:
                        self.fail("fixture CNG must stop before opening a key")
                else:
                    with self.assertRaises(PermissionError), signer:
                        self.fail("unexpectedly reached CNG")
                self.assertEqual(provider.call_count, int(passes))

    @unittest.skipUnless(os.name == "nt", "requires Windows CNG")
    def test_enrolled_pins_public_key_and_rejects_exportable_policy(self):
        sid = "S-1-5-21-1-2-3-1000"
        key = EnrolledReceiptSigner("teamup-kimiwork-receipt-fixture",
                                    expected_service_sid=sid, expected_public_key_hex="a" * 128)
        api = Mock()

        def provider(output, *_):
            output._obj.value = 1
            return 0

        def open_key(_provider, output, *_):
            output._obj.value = 2
            return 0

        def export(_key, _external, name, _parameters, output, _capacity, written, _flags):
            self.assertEqual("ECCPUBLICBLOB", name)
            output.raw = b"ECS1" + (32).to_bytes(4, "little") + b"\x11" * 64
            written._obj.value = 72
            return 0

        api.NCryptOpenStorageProvider.side_effect = provider
        api.NCryptOpenKey.side_effect = open_key
        api.NCryptExportKey.side_effect = export
        with patch("trisession.intent_signing.get_current_windows_token_identity", return_value=SimpleNamespace(
                identity_complete=True, user_sid=sid)), patch(
                "trisession.intent_signing._configure_key_storage", return_value=api):
            with patch.object(key, "_property", return_value=1):
                with self.assertRaisesRegex(PermissionError, "non-exportable"), key:
                    self.fail("exportable key accepted")
                api.NCryptExportKey.assert_not_called()
            with patch.object(key, "_property", return_value=0):
                with self.assertRaisesRegex(PermissionError, "public key mismatch"), key:
                    self.fail("mismatched public key accepted")
            self.assertEqual(4, api.NCryptFreeObject.call_count)
            api.NCryptSignHash.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "requires Windows security descriptors")
    def test_machine_key_dacl_checks_owner_protection_and_exact_rights(self):
        service = "S-1-5-21-1-2-3-1000"
        allowed = f"O:BAD:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GR;;;{service})"
        for sddl in (
            allowed,
            allowed.replace("O:BA", "O:SY"),
            allowed.replace(";;GR;", ";;0x120089;"),
            allowed.replace(";;GR;", ";;0x80120089;"),
            allowed.replace("D:P", "D:"),
            allowed.replace("O:BA", "O:" + service),
            allowed + "(A;;GR;;;WD)",
            allowed + f"(A;;GR;;;{service})",
            allowed.replace(";;GR;", ";;GA;"),
            allowed.replace(";;GR;", ";;0x160089;"),
            allowed.replace("(A;;GR;", "(D;;GR;"),
            "O:BAD:P(A;;GA;;;SY)(A;;GA;;;BA)",
        ):
            with self.subTest(sddl=sddl):
                descriptor = ctypes.c_void_p()
                self.assertTrue(_ADVAPI32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                    sddl, 1, ctypes.byref(descriptor), None))
                try:
                    if sddl in (allowed, allowed.replace("O:BA", "O:SY"),
                                allowed.replace(";;GR;", ";;0x120089;"),
                                allowed.replace(";;GR;", ";;0x80120089;")):
                        _assert_machine_key_permissions(descriptor, service)
                    else:
                        with self.assertRaises(PermissionError):
                            _assert_machine_key_permissions(descriptor, service)
                finally:
                    _K32.LocalFree(descriptor)

    def test_verifier_rejects_invalid_wire_format(self):
        pair = "11" * 64
        self.assertFalse(verify_receipt("zz" * 64, b"x", pair))
        self.assertFalse(verify_receipt(pair, b"x", " " + pair[:-1]))
        self.assertFalse(verify_receipt(pair, "not bytes", pair))
