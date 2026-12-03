"""Phase 3 P0-3 tests: preflight SHA-256 verification, upgrade journal, rollback & heal planner."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from trisession import upgrade_engine


class UpgradeEngineTests(unittest.TestCase):
    def test_preflight_plan_journal_and_heal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bundle = root / "bundle"
            bundle.mkdir()
            runtime = root / "runtime.zip"
            runtime.write_bytes(b"zip")
            manifest = bundle / "manifest.json"
            launcher = bundle / "Start-SixHostSharedPilot.ps1"
            manifest.write_text(json.dumps({"production": True, "tag": "abcdef12"}), encoding="utf-8")
            launcher.write_text("Write-Output 'ok'\n", encoding="utf-8")

            m_sha = hashlib.sha256(manifest.read_bytes()).hexdigest().upper()
            l_sha = hashlib.sha256(launcher.read_bytes()).hexdigest().upper()

            # Missing/bad pins or tag collision must fail closed
            with self.assertRaisesRegex(ValueError, "external_pins_required"):
                upgrade_engine.verify_bundle_preflight(
                    bundle, runtime, manifest_sha256="bad", launcher_sha256=l_sha
                )
            with self.assertRaisesRegex(ValueError, "upgrade_tag_collision"):
                upgrade_engine.verify_bundle_preflight(
                    bundle, runtime, manifest_sha256=m_sha, launcher_sha256=l_sha, active_tag="abcdef12"
                )

            plan = upgrade_engine.build_upgrade_plan(
                bundle_dir=bundle,
                runtime_archive=runtime,
                manifest_sha256=m_sha,
                launcher_sha256=l_sha,
                active_tag="12345678",
            )
            self.assertEqual(plan["targetTag"], "abcdef12")
            self.assertEqual(plan["activeTag"], "12345678")
            self.assertEqual(plan["state"], "blocked")
            self.assertEqual(plan["reason"], "upgrade_same_ledger_required")
            self.assertFalse(plan["rollbackAvailable"])
            self.assertEqual(plan["phases"], [])

            journal = root / "journal.json"
            self.assertEqual(upgrade_engine.read_upgrade_status(journal)["journalStatus"], "absent")
            former_success = {
                "schema": "teamup.upgrade_status.v1",
                "state": "completed",
                "phase": "health_gate",
                "activeTag": "12345678",
                "targetTag": "abcdef12",
                "rollbackAvailable": True,
                "lastError": "private detail",
                "updatedAt": "2026-12-03T08:21:01.0133365Z",
            }
            journal.write_text(json.dumps(former_success), encoding="utf-8-sig")
            status = upgrade_engine.read_upgrade_status(journal)
            self.assertEqual(status["state"], "blocked")
            self.assertEqual(status["reportedState"], "completed")
            self.assertEqual(status["journalStatus"], "historical_unverified")
            self.assertEqual(status["targetTag"], "abcdef12")
            self.assertFalse(status["rollbackAvailable"])
            self.assertNotIn("private detail", json.dumps(status))

            journal.write_text(json.dumps({**former_success, "state": []}), encoding="utf-8")
            self.assertEqual(upgrade_engine.read_upgrade_status(journal)["journalStatus"], "invalid")

            heal = upgrade_engine.build_heal_plan({
                "services": {"TeamUpCoordinator": "Stopped", "TeamUpSigner": "Running", "TeamUpVerifier": "Missing"},
                "board": {"running": False},
                "desktopRunner": {"running": True},
                "lockCount": 1,
            })
            self.assertEqual(heal["restartServices"], ["TeamUpCoordinator"])
            self.assertTrue(heal["requiresCloseoutSeal"])
            self.assertFalse(heal["canCompleteFromHighIlAlone"])


if __name__ == "__main__":
    unittest.main()
