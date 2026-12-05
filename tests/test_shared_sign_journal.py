"""Isolated signer journal tests; no real keys or Windows user tokens."""
import hashlib
import subprocess
import sys
from pathlib import Path
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from scripts.codex_final_pilot import journaled_shared_sign, shared_sign_once, load_shared_signer_descriptor


class SharedSignerJournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.request = 'final-' + 'a' * 24
        self.statement = {'nonce': 'b' * 32, 'expires_at': time.time() + 120}
        self.signed = 0
        self.submitted = 0
        self.committed = False

    def sign(self, payload):
        self.signed += 1
        return hashlib.sha256(payload).hexdigest()

    def verify(self, payload, signature):
        return hashlib.sha256(payload).hexdigest() == signature

    def status(self):
        if not self.committed:
            return {'ok': True, 'state': 'approved', 'requestId': self.request, 'statement': self.statement}
        return {'ok': True, 'state': 'historical_committed', 'requestId': self.request,
                'consumedNonceSha256': hashlib.sha256(self.statement['nonce'].encode()).hexdigest()}

    def submit(self, grant):
        self.submitted += 1
        self.committed = True

    def run_sign(self, **kwargs):
        return journaled_shared_sign(self.directory, self.request, self.statement,
                                     sign_once=kwargs.get('sign', self.sign), verify_signature=self.verify,
                                     submit_once=kwargs.get('submit', self.submit), readback=kwargs.get('status', self.status))

    def test_signing_crash_is_unknown_and_never_resigns(self):
        def crash(payload):
            self.sign(payload)
            raise RuntimeError('simulated crash after CNG call')
        with self.assertRaises(RuntimeError):
            self.run_sign(sign=crash)
        self.assertEqual(self.run_sign()['state'], 'sign_outcome_unknown')
        self.assertEqual((self.signed, self.submitted), (1, 0))

    def test_crash_before_cng_call_is_unknown_and_never_signs_on_restart(self):
        def crash(_payload):
            raise RuntimeError('simulated crash before CNG call')
        with self.assertRaises(RuntimeError):
            self.run_sign(sign=crash)
        self.assertEqual(self.run_sign()['state'], 'sign_outcome_unknown')
        self.assertEqual((self.signed, self.submitted), (0, 0))

    def test_signed_before_submission_resumes_without_resigning(self):
        calls = 0
        def crash_after_signed():
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError('simulated crash after signing')
            return self.status()
        with self.assertRaises(RuntimeError):
            self.run_sign(status=crash_after_signed)
        self.assertEqual(self.run_sign()['state'], 'historical_committed')
        self.assertEqual(self.run_sign()['state'], 'historical_committed')
        self.assertEqual((self.signed, self.submitted), (1, 1))

    def test_unknown_submission_is_never_resent(self):
        def crash_submit(grant):
            self.submitted += 1
            raise RuntimeError('lost response')
        with self.assertRaises(RuntimeError):
            self.run_sign(submit=crash_submit)
        self.assertEqual(self.run_sign()['state'], 'needs_verification')
        self.assertEqual((self.signed, self.submitted), (1, 1))
        self.committed = True
        self.assertEqual(self.run_sign()['state'], 'historical_committed')
        self.assertEqual((self.signed, self.submitted), (1, 1))

    def test_replacement_before_signing_requires_no_side_effect(self):
        replacement = {'ok': True, 'state': 'pending_human_approval', 'requestId': 'final-' + 'd' * 24}
        self.assertEqual(self.run_sign(status=lambda: replacement)['state'], 'approval_task_inactive')
        self.assertEqual((self.signed, self.submitted), (0, 0))
        self.assertFalse(any(self.directory.glob('*.json')))

    def test_cancel_after_signing_stops_before_submission(self):
        active = iter([self.status(), {'ok': False, 'code': 'approval_task_inactive'}])
        self.assertEqual(self.run_sign(status=lambda: next(active))['state'], 'approval_task_inactive')
        self.assertEqual((self.signed, self.submitted), (1, 0))

    def test_replacement_does_not_clear_unknown_submission(self):
        def crash_submit(_grant):
            self.submitted += 1
            raise RuntimeError('lost response')

        with self.assertRaises(RuntimeError):
            self.run_sign(submit=crash_submit)
        replacement = {'ok': True, 'state': 'pending_human_approval', 'requestId': 'final-' + 'd' * 24}
        self.assertEqual(self.run_sign(status=lambda: replacement)['state'], 'needs_verification')
        self.assertEqual((self.signed, self.submitted), (1, 1))

    def test_unknown_authoritative_status_never_signs_or_submits(self):
        self.assertEqual(self.run_sign(status=lambda: {'state': 'needs_verification'})['state'], 'needs_verification')
        self.assertEqual((self.signed, self.submitted), (0, 0))
        self.assertFalse(any(self.directory.glob('*.json')))

    def test_other_process_cannot_sign_while_journal_is_locked(self):
        from trisession.lifecycle import _exclusive_lock_handle
        child = r'''
import pathlib, sys, time
from scripts.codex_final_pilot import journaled_shared_sign
root = pathlib.Path(sys.argv[1])
statement = {'nonce': 'b' * 32, 'expires_at': time.time() + 120}
request = 'final-' + 'a' * 24
def sign(_payload):
    (root / 'unexpected-sign').write_text('called')
    return 'synthetic'
try:
    journaled_shared_sign(root, request, statement, sign_once=sign,
        verify_signature=lambda *_: True, submit_once=lambda *_: None,
        readback=lambda: {'ok': True, 'state': 'approved', 'requestId': request, 'statement': statement})
except OSError as exc:
    print(getattr(exc, 'winerror', None))
'''
        lock = self.directory / ('sign-journal-' + self.request + '.lock')
        with _exclusive_lock_handle(lock):
            result = subprocess.run([sys.executable, '-B', '-c', child, str(self.directory)],
                                    capture_output=True, text=True, timeout=10,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), '32')
            self.assertFalse((self.directory / 'unexpected-sign').exists())
        self.assertEqual(self.run_sign()['state'], 'historical_committed')
        self.assertEqual((self.signed, self.submitted), (1, 1))

    def test_signer_descriptor_rejects_signer_writable_parent(self):
        config_dir = self.directory / 'signer-config'
        config_dir.mkdir()
        (config_dir / 'connection.json').write_text('{"signerSid":"S-signer"}', encoding='utf-8')
        with patch('trisession.admin_auth.verify_protected_path', return_value=True), \
             patch('trisession.admin_auth._path_access_is_protected', return_value=True):
            self.assertEqual(load_shared_signer_descriptor(self.directory, 'S-signer')['signerSid'], 'S-signer')
        with patch('trisession.admin_auth.verify_protected_path', return_value=True), \
             patch('trisession.admin_auth._path_access_is_protected', side_effect=[True, True, False]):
            with self.assertRaises(PermissionError):
                load_shared_signer_descriptor(self.directory, 'S-signer')

    def test_untrusted_journal_never_signs_or_submits(self):
        with self.assertRaises(PermissionError):
            journaled_shared_sign(self.directory, self.request, self.statement, sign_once=self.sign,
                                  verify_signature=self.verify, submit_once=self.submit,
                                  readback=self.status, verify_journal=lambda _path: False)
        self.assertEqual((self.signed, self.submitted), (0, 0))

    def test_changed_statement_and_expiry_fail_closed(self):
        self.statement['expires_at'] = time.time() - 1
        self.assertEqual(self.run_sign()['state'], 'approval_expired')
        self.assertEqual((self.signed, self.submitted), (0, 0))

    def test_shared_entry_verifies_signer_and_uses_journal(self):
        key = 'ab' * 64
        config = {'signerSid': 'S-test-signer', 'coordinatorSid': 'S-test-service',
                  'deploymentId': 'DEP-SIX-TEST-1234abcd', 'ledgerId': 'LEDGER-SIX-TEST-1234abcd',
                  'keyName': 'teamup-codex-acceptor-1234abcd', 'keyPublic': key,
                  'fingerprint': hashlib.sha256(bytes.fromhex(key)).hexdigest(), 'sessionDigest': 'c' * 64,
                  'pipe': r'\\.\pipe\synthetic-only'}
        self.statement.update(issuer_id='codex-independent', role='codex', action='accept_task', task_id='T-test',
                              deployment_id=config['deploymentId'], ledger_id=config['ledgerId'], root_generation=1,
                              material_sha256=config['fingerprint'], session_digest=config['sessionDigest'])
        token = SimpleNamespace(identity_complete=True, source='windows_process_token', user_sid=config['signerSid'],
                                integrity_level='Medium', elevated=False, is_admin=False,
                                admin_group_present=False, ui_access=False)
        owner = self
        class Key:
            def __init__(self, *args, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def sign(self, payload): return owner.sign(payload)
        def pipe(_c, req):
            if req['op'] == 'accept_intent':
                return self.status()
            self.submit(req['grant'])
            return {'ok': True}
        with patch('scripts.codex_final_pilot.get_current_windows_token_identity', return_value=token), \
             patch('trisession.admin_auth.verify_protected_path', return_value=True), \
             patch('scripts.codex_final_pilot.call', side_effect=pipe), \
             patch('scripts.codex_final_pilot.EnrolledReceiptSigner', Key), \
             patch('scripts.codex_final_pilot.verify_receipt', side_effect=lambda _pk, data, sig: self.verify(data, sig)):
            self.assertEqual(shared_sign_once(config, 'T-test', self.directory)['state'], 'historical_committed')
            self.assertEqual(shared_sign_once(config, 'T-test', self.directory)['state'], 'historical_committed')
            self.assertEqual((self.signed, self.submitted), (1, 1))
            token.user_sid = 'S-wrong'
            with self.assertRaises(PermissionError):
                shared_sign_once(config, 'T-test', self.directory)


if __name__ == '__main__':
    unittest.main()
