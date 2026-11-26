from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest

from trisession.intent_signing import EphemeralReceiptSigner, verify_receipt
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

    def test_verifier_rejects_invalid_wire_format(self):
        pair = "11" * 64
        self.assertFalse(verify_receipt("zz" * 64, b"x", pair))
        self.assertFalse(verify_receipt(pair, b"x", " " + pair[:-1]))
        self.assertFalse(verify_receipt(pair, "not bytes", pair))
