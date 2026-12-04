from __future__ import annotations

from contextlib import nullcontext
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trisession import kimi_renewal
from trisession.headless_job import HeadlessProcessResult, run_headless_process


@unittest.skipUnless(os.name == "nt", "requires Windows Job Object and transactional NTFS")
class KimiRenewalTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.home = Path(self.folder.name)
        self.profile = kimi_renewal.managed_profile(self.home)
        self.profile.credential.parent.mkdir(parents=True)
        self.profile.root.joinpath("device_id").write_bytes(b"fixture-local-device")
        self.config = self.profile.root / "config.toml"
        self.config.write_bytes(b'telemetry = false\n')
        self.previous = self.token("fixture-before")
        self.updated = self.token("fixture-after", ttl=900)
        self.profile.credential.write_bytes(self.previous)

    def token(self, label, *, ttl=300):
        return json.dumps({"access_token": label + "-access", "refresh_token": label + "-refresh",
                           "expires_at": int(time.time()) + ttl}).encode()

    def run_login(self, mode, launch, *, cancelled=lambda: False, saw_challenge=lambda: False):
        return kimi_renewal.run_login(self.home, region="mainland-cn", mode=mode,
                                      launch=launch, cancelled=cancelled, saw_challenge=saw_challenge)

    def test_renew_serializes_native_write_and_does_not_import_staged_config(self):
        seen = []

        def launch(stage, region, timeout):
            self.assertEqual((region, timeout), ("mainland-cn", 60))
            staged_token = stage / "credentials" / "kimi-code.json"
            self.assertEqual(staged_token.read_bytes(), self.previous)
            self.assertEqual((stage / "device_id").read_bytes(), b"fixture-local-device")
            with self.assertRaises(OSError):
                self.profile.credential.write_bytes(b"unrelated concurrent writer")
            staged_token.write_bytes(self.updated)
            stage.joinpath("config.toml").write_bytes(b"new cli config")
            seen.append(stage)
            return HeadlessProcessResult("exited", 0, b"", b"")

        self.assertTrue(self.run_login("renew", launch))
        self.assertEqual(self.profile.credential.read_bytes(), self.updated)
        self.assertEqual(self.config.read_bytes(), b'telemetry = false\n')
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0].exists())

    def test_fresh_renew_is_an_explicit_noop_and_unexpected_challenge_rolls_back(self):
        self.assertFalse(self.run_login("renew", lambda *_: HeadlessProcessResult("exited", 0, b"", b"")))
        with self.assertRaisesRegex(kimi_renewal.KimiAuthError, "^kimi_renewal_required$"):
            self.run_login("renew", lambda *_: HeadlessProcessResult("cancelled", 1, b"", b""),
                           saw_challenge=lambda: True)
        self.assertEqual(self.profile.credential.read_bytes(), self.previous)

    def test_switch_rejects_native_credentials_changed_during_device_login(self):
        def launch(stage, *_):
            staged = stage / "credentials" / "kimi-code.json"
            self.assertFalse(staged.exists())
            staged.parent.mkdir()
            staged.write_bytes(self.updated)
            self.profile.credential.write_bytes(b"separate official command changed credentials")
            return HeadlessProcessResult("exited", 0, b"", b"")

        with self.assertRaisesRegex(kimi_renewal.KimiAuthError, "^kimi_switch_conflict$"):
            self.run_login("switch", launch)
        self.assertEqual(self.profile.credential.read_bytes(), b"separate official command changed credentials")

    def test_switch_adds_fresh_native_credentials_and_rejects_expired_results(self):
        self.profile.credential.unlink()

        def launch_with(candidate):
            def launch(stage, *_):
                staged = stage / "credentials" / "kimi-code.json"
                staged.parent.mkdir()
                staged.write_bytes(candidate)
                return HeadlessProcessResult("exited", 0, b"", b"")
            return launch

        with self.assertRaisesRegex(kimi_renewal.KimiAuthError, "^kimi_credential_unverified$"):
            self.run_login("switch", launch_with(self.token("fixture-expired", ttl=-5)))
        self.assertFalse(self.profile.credential.exists())
        self.assertTrue(self.run_login("switch", launch_with(self.updated)))
        self.assertEqual(self.profile.credential.read_bytes(), self.updated)

    def test_managed_login_keeps_the_temporary_profile_separate_from_working_directory(self):
        from window import kimi_board as board

        argv = [str(self.home / "kimi.exe"), "login", "--region", "mainland-cn"]
        seen = []

        def process(command, cwd, *, env, **kwargs):
            self.assertEqual(cwd, self.home)
            if command != argv:
                return HeadlessProcessResult("exited", 0, b"", b"")
            stage = Path(env["KIMI_CODE_HOME"])
            self.assertNotEqual(cwd, stage)
            self.assertEqual(env["PATH"], "")
            staged_token = stage / "credentials" / "kimi-code.json"
            staged_token.write_bytes(self.updated)
            seen.append(stage)
            return HeadlessProcessResult("exited", 0, b"", b"")

        with (patch.object(Path, "home", return_value=self.home),
              patch.object(board, "_official_login_command", return_value=nullcontext((argv, {"Path": "fixture"}))),
              patch("trisession.headless_job.run_headless_process", side_effect=process)):
            self.assertTrue(board._run_managed_kimi_login(
                self.home, "mainland-cn", "renew", board._LoginCapture(), lambda: False,
            ))
        self.assertEqual(self.profile.credential.read_bytes(), self.updated)
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0].exists())

    def test_output_observation_drains_both_streams_with_bounded_job(self):
        stdout, stderr = bytearray(), bytearray()
        observed = {"stdout": stdout, "stderr": stderr}

        def capture(label, chunk):
            observed[label].extend(chunk)

        command = [sys.executable, "-I", "-S", "-c",
                   "import sys, time; print('ready', flush=True); "
                   "print('error-code', file=sys.stderr, flush=True); time.sleep(20)"]
        process = run_headless_process(command, self.home, timeout=10, on_output=capture,
                                       cancelled=lambda: bool(stdout and stderr))
        self.assertEqual(process.status, "cancelled")
        self.assertEqual((stdout.strip(), stderr.strip()), (b"ready", b"error-code"))
        process = run_headless_process(
            [sys.executable, "-I", "-S", "-c", "print('x' * 8000)"], self.home,
            timeout=10, output_limit=100, on_output=lambda *_: None,
        )
        self.assertEqual(process.status, "output_limit")
        self.assertEqual(len(process.stdout) + len(process.stderr), 100)
