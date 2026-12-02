"""Phase 3 P0-2 tests: six-host config detection, drift diff, atomic rewire & rollback."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from trisession import host_rewire


class HostRewireTests(unittest.TestCase):
    def test_inspect_apply_rewire_and_rollback_without_secret_leakage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            pub = root / "public"
            backup = root / "backup"
            home.mkdir()
            pub.mkdir()

            secret = "sk-secret-do-not-leak-998877"
            oc_cfg = home / ".config" / "opencode" / "opencode.json"
            oc_cfg.parent.mkdir(parents=True)
            oc_orig = {"provider": {"x": {"api_key": secret}}, "model": "x/fast"}
            oc_cfg.write_text(json.dumps(oc_orig), encoding="utf-8")

            dsh_cfg = home / "AppData" / "Roaming" / "deepseek-harness" / "dsh-shared-config.json"
            dsh_cfg.parent.mkdir(parents=True)
            dsh_cfg.write_text(json.dumps({"other": 1}), encoding="utf-8")

            (pub / "coordinator-client.json").write_text(
                json.dumps({"coordinator_pipe": r"\\.\pipe\teamup-r9-six-abcd1234"}),
                encoding="utf-8",
            )
            (pub / "dsh-shared-config.json").write_text(
                json.dumps({"guard": {"sharedLedgerPilot": True, "targetSessionId": "DSH-1"}}),
                encoding="utf-8",
            )
            (pub / "opencode-config.json").write_text("{}", encoding="utf-8")

            with patch.object(host_rewire, "_assert_no_reparse_ancestors"):
                status = host_rewire.inspect_hosts(home, public_dir=pub)
                self.assertEqual(status["schema"], "teamup.host_rewire_status.v1")
                self.assertEqual(status["hosts"]["opencode"]["status"], "synced")
                self.assertEqual(status["hosts"]["dsh"]["status"], "synced")
                self.assertEqual(status["hosts"]["codex"]["status"], "missing")
                self.assertNotIn(secret, json.dumps(status))

                plan = host_rewire.plan_rewire(home, pub, hosts=("opencode", "dsh"))
                self.assertEqual(len(plan["operations"]), 2)

                res = host_rewire.apply_rewire(home, pub, hosts=("opencode", "dsh"), backup_dir=backup)
                self.assertTrue(res["ok"], res)
                self.assertFalse(res["rolledBack"])
                dsh_after = json.loads(dsh_cfg.read_text(encoding="utf-8"))
                self.assertEqual(dsh_after["guard"]["sharedLedgerPilot"], True)
                self.assertEqual(dsh_after["teamupMeta"]["rewired"], True)

                # Rollback restores exact original bytes for both files
                rb = host_rewire.rollback_rewire(backup)
                self.assertTrue(rb["ok"])
                self.assertEqual(rb["restoredCount"], 2)
                self.assertEqual(json.loads(dsh_cfg.read_text(encoding="utf-8")), {"other": 1})
                self.assertEqual(json.loads(oc_cfg.read_text(encoding="utf-8")), oc_orig)


if __name__ == "__main__":
    unittest.main()
