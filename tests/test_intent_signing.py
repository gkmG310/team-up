from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from trisession.intent_signing import EnrolledReceiptSigner, EphemeralReceiptSigner, verify_receipt
from trisession.admin_auth import get_current_windows_token_identity
from trisession.kimiwork_intents import Binding, IntentLedger, receipt_bytes


class IntentSigningTests(unittest.TestCase):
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

    def test_verifier_rejects_invalid_wire_format(self):
        pair = "11" * 64
        self.assertFalse(verify_receipt("zz" * 64, b"x", pair))
        self.assertFalse(verify_receipt(pair, b"x", " " + pair[:-1]))
        self.assertFalse(verify_receipt(pair, "not bytes", pair))
