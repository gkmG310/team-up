"""Host rewire status and byte-verified recovery of desktop profile backups."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from trisession import host_rewire


class HostRewireTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.home = root / "home"
        self.public = root / "public"
        self.backup = root / "backup"
        for directory in (self.home, self.public, self.backup):
            directory.mkdir()

    def _entry(self, host, before, after):
        target = self.home / host_rewire._HOST_TARGETS[host][0]
        target.parent.mkdir(parents=True)
        target.write_bytes(after)
        backup_file = self.backup / f"{host}.bak"
        backup_file.write_bytes(before)
        return {
            "host": host, "targetPath": str(target), "backupPath": str(backup_file),
            "existed": True, "originalSha256": hashlib.sha256(before).hexdigest(),
            "appliedSha256": hashlib.sha256(after).hexdigest(),
        }

    def _write_journal(self, entries):
        (self.backup / "journal.json").write_text(json.dumps({
            "schema": "teamup.host_rewire_journal.v1", "homeRoot": str(self.home), "entries": entries,
        }), encoding="utf-8")

    def test_preload_and_profile_file_presence_does_not_prove_host_binding(self):
        secret = "private-fixture-token"
        profile = self.home / host_rewire._HOST_TARGETS["opencode"][0]
        profile.parent.mkdir(parents=True)
        config = json.dumps({"token": secret})
        profile.write_text(config, encoding="utf-8")
        (self.public / "opencode-config.json").write_text("{}", encoding="utf-8")

        with patch.object(host_rewire, "verify_protected_path", return_value=True):
            status = host_rewire.inspect_hosts(self.home, public_dir=self.public)
        self.assertEqual(status["schema"], "teamup.host_rewire_status.v1")
        self.assertEqual(status["hosts"]["opencode"]["status"], "unverified")
        self.assertTrue(status["hosts"]["opencode"]["preloadReady"])
        self.assertFalse(status["hosts"]["opencode"]["bindingVerified"])
        self.assertEqual(status["summary"]["synced"], 0)
        self.assertNotIn(secret, json.dumps(status))

        plan = host_rewire.plan_rewire(self.home, self.public)
        self.assertEqual(plan["state"], "blocked")
        self.assertFalse(plan["operations"])
        result = host_rewire.apply_rewire(self.home, self.public, backup_dir=self.backup / "unused")
        self.assertFalse(result["ok"])
        self.assertEqual(profile.read_text(encoding="utf-8"), config)
        self.assertFalse((self.backup / "unused").exists())

    def test_recovery_checks_both_backups_before_writes_and_confirms_restored_bytes(self):
        oc = self._entry("opencode", b"before-oc", b"after-oc")
        dsh = self._entry("dsh", b"before-dsh", b"after-dsh")
        self._write_journal([oc, dsh])
        oc_backup = Path(oc["backupPath"])
        oc_backup.write_bytes(b"corrupt")
        result = host_rewire.rollback_rewire(self.backup, home_dir=self.home)
        self.assertEqual(result, {"ok": False, "code": "rewire_backup_unverified", "restoredCount": 0})
        self.assertEqual(Path(dsh["targetPath"]).read_bytes(), b"after-dsh")

        oc_backup.write_bytes(b"before-oc")
        result = host_rewire.rollback_rewire(self.backup, home_dir=self.home)
        self.assertEqual(result, {"ok": True, "restoredCount": 2})
        self.assertEqual(Path(oc["targetPath"]).read_bytes(), b"before-oc")
        self.assertEqual(Path(dsh["targetPath"]).read_bytes(), b"before-dsh")
        self.assertEqual(host_rewire.rollback_rewire(self.backup, home_dir=self.home)["restoredCount"], 0)

    def test_rewire_reports_optional_zcode_only_with_protected_runner(self):
        pin = self.public / "headless-runner.json"
        pin.write_text(json.dumps({"cli": {"zcode": {
            "sha256": "a" * 64, "entrySha256": "b" * 64, "providerSha256": "c" * 64,
        }}}), encoding="utf-8")
        with patch.object(host_rewire, "verify_protected_path", return_value=False):
            absent = host_rewire.inspect_hosts(self.home, public_dir=self.public)
        self.assertEqual(absent["summary"]["total"], 6)
        with patch.object(host_rewire, "verify_protected_path", return_value=True):
            state = host_rewire.inspect_hosts(self.home, public_dir=self.public)
        self.assertEqual(state["summary"]["total"], 7)
        self.assertEqual(state["hosts"]["zcode"]["status"], "missing")
        self.assertFalse(state["hosts"]["zcode"]["bindingVerified"])

    def test_recovery_keeps_unproven_or_later_user_changes(self):
        entry = self._entry("dsh", b"before", b"after")
        target = Path(entry["targetPath"])
        self._write_journal([entry])
        target.write_bytes(b"later change")
        self.assertFalse(host_rewire.rollback_rewire(self.backup, home_dir=self.home)["ok"])
        self.assertEqual(target.read_bytes(), b"later change")

        target.write_bytes(b"after")
        entry.pop("appliedSha256")
        self._write_journal([entry])
        self.assertFalse(host_rewire.rollback_rewire(self.backup, home_dir=self.home)["ok"])
        self.assertEqual(target.read_bytes(), b"after")
        self.assertFalse(host_rewire.rollback_rewire(self.backup, home_dir=self.public)["ok"])

    def test_recovery_does_not_claim_write_without_readback(self):
        self._write_journal([self._entry("dsh", b"before", b"after")])
        with patch.object(host_rewire, "_atomic_write_bytes"):
            result = host_rewire.rollback_rewire(self.backup, home_dir=self.home)
        self.assertEqual(result, {"ok": False, "code": "rewire_restore_unverified", "restoredCount": 0})


if __name__ == "__main__":
    unittest.main()
