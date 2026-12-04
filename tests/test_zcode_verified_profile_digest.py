"""Synthetic credential status binding; does not perform a real login."""
import json
from pathlib import Path
import tempfile
import unittest

from scripts import host_credential_dialog as dialog
from trisession.core import digest


class VerifiedProfileDigestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.profile = self.root / 'profile'
        self.profile.mkdir()
        self.status = self.profile / 'host-credentials-status.json'

    def submit(self, verifier):
        return dialog.execute_credential_submission(
            mode='manual', home_dir=self.root, profile_dir=self.profile, status_path=self.status,
            providers=[], selected_index=0, model_id='fixture-model', raw_key='fixture-secret',
            verifier=verifier,
        )

    def test_success_binds_exact_config_but_public_status_omits_digest(self):
        ok, result = self.submit(lambda _meta, _profile: {'ok': True, 'verified': True, 'exitCode': 0})
        self.assertTrue(ok)
        config = json.loads((self.profile / '.zcode/v2/provider_config.json').read_text(encoding='utf-8'))
        raw_status = json.loads(self.status.read_text(encoding='utf-8'))
        self.assertEqual(raw_status['profileDigest'], digest(config))
        self.assertNotIn('profileDigest', result)
        self.assertNotIn('profileDigest', dialog.read_sanitized_host_status(self.status))
        self.assertNotIn('fixture-secret', self.status.read_text(encoding='utf-8'))

    def test_failed_or_interrupted_attempt_invalidates_old_verified_status(self):
        self.assertTrue(self.submit(lambda *_: {'ok': True, 'verified': True})[0])
        ok, _ = self.submit(lambda *_: {'ok': False, 'verified': False})
        self.assertFalse(ok)
        status = json.loads(self.status.read_text(encoding='utf-8'))
        self.assertFalse(status['verified'])
        self.assertNotIn('profileDigest', status)
        self.assertTrue(self.submit(lambda *_: {'ok': True, 'verified': True})[0])
        def interrupted(*_):
            raise OSError('synthetic interruption')
        with self.assertRaises(OSError):
            self.submit(interrupted)
        status = json.loads(self.status.read_text(encoding='utf-8'))
        self.assertFalse(status['verified'])
        self.assertNotIn('profileDigest', status)

    def test_same_model_provider_url_but_changed_key_rejects_success(self):
        def change(_meta, profile):
            path = profile / '.zcode/v2/provider_config.json'
            text = path.read_text(encoding='utf-8')
            path.write_text(text.replace('fixture-secret', 'other-secret'), encoding='utf-8')
            return {'ok': True, 'verified': True}
        ok, _ = self.submit(change)
        self.assertFalse(ok)
        status = json.loads(self.status.read_text(encoding='utf-8'))
        self.assertFalse(status['verified'])
        self.assertNotIn('profileDigest', status)

    def test_verifier_without_explicit_verified_flag_fails_closed(self):
        ok, _ = self.submit(lambda *_: {'ok': True})
        self.assertFalse(ok)
        self.assertNotIn('profileDigest', json.loads(self.status.read_text(encoding='utf-8')))
