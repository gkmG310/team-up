"""Phase 3 P0-1 tests: standalone Medium-IL tray ops controller."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import tray_ops


from tests.test_teamup20_workbench_api import TeamUp20WorkbenchApiTests


class TrayOpsTests(unittest.TestCase):
    def test_loopback_validation_and_menu_model(self):
        with self.assertRaises(ValueError):
            tray_ops._assert_loopback_url("https://example.com:8766/")
        with self.assertRaises(ValueError):
            tray_ops._assert_loopback_url("http://192.168.1.5:8766/")

        with self.assertRaises(ValueError):
            tray_ops._assert_loopback_url("http://user:pass@localhost:8766/")
        self.assertEqual(tray_ops._assert_loopback_url("http://localhost:8766/"), "http://127.0.0.1:8766/")

        menu = tray_ops.build_tray_menu_model(
            {"overallStatus": "healthy"},
            rewire_status={"summary": {"synced": 5, "total": 6}},
            upgrade_status={"state": "verified_ready"},
            pending_count=2,
        )
        self.assertEqual(menu["schema"], "teamup.tray_ops_menu.v1")
        self.assertEqual(menu["summaryBadge"], "待确认 2 项")
        self.assertEqual(menu["rewireSynced"], 5)
        self.assertEqual(menu["upgradeState"], "verified_ready")
        ids = {item["id"] for item in menu["items"]}
        self.assertEqual(ids, {"open_workbench", "focus_approval", "status_refresh", "service_start", "service_stop"})
        self.assertFalse(next(item["enabled"] for item in menu["items"] if item["id"] == "service_start"))

    def test_dispatch_actions_and_cli_menu_json(self):
        opened = []
        res_open = tray_ops.dispatch_tray_action(
            "open_workbench",
            board_url="http://127.0.0.1:8766/",
            open_url=opened.append,
        )
        self.assertTrue(res_open["ok"])
        self.assertEqual(opened, ["http://127.0.0.1:8766/"])

        res_focus = tray_ops.dispatch_tray_action(
            "focus_approval",
            focus_fn=lambda: {"ok": False, "reason": "untrusted_window_identity"},
        )
        self.assertFalse(res_focus["ok"])
        self.assertEqual(res_focus["reason"], "untrusted_window_identity")

        proc = subprocess.run(
            [sys.executable, "-B", "scripts/tray_ops.py", "--menu-json", "--pending-count", "1"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["summaryBadge"], "待确认 1 项")


    def test_service_actions_require_verified_medium_context_and_readback(self):
        with patch.object(tray_ops, "_medium_desktop_identity", return_value=False):
            result = tray_ops.dispatch_tray_action("service_stop", service_control_sha256="A" * 64)
            self.assertEqual(result["code"], "tray_medium_desktop_required")

        if sys.platform != "win32":
            return
        script = Path(r"C:\ProgramData\TeamUpR9SixProd-abcdef12\public\client\scripts\TeamUpServiceControl.ps1")
        with patch.object(tray_ops, "_installed_service_helper", return_value=(script, "")), \
                patch.object(tray_ops.subprocess, "run") as run:
            run.return_value = SimpleNamespace(returncode=0, stdout=b"")
            result = tray_ops.dispatch_tray_action("service_start", service_control_sha256="A" * 64)
            self.assertEqual(result["code"], "tray_service_outcome_unverified")
            command = base64.b64decode(run.call_args.args[0][-1]).decode("utf-16-le")
            self.assertIn("A" * 64, command)
            self.assertIn("-Action Start", command)
            self.assertNotIn("RunAs", command)

            run.return_value.stdout = b"TEAMUP_SCM_READBACK_OK\r\n"
            result = tray_ops.dispatch_tray_action("service_stop", service_control_sha256="B" * 64)
            self.assertEqual(result, {"ok": True, "scmState": "Stopped", "desktopHealthVerified": False})

            run.side_effect = subprocess.TimeoutExpired("powershell.exe", 300)
            result = tray_ops.dispatch_tray_action("service_stop", service_control_sha256="B" * 64)
            self.assertEqual(result["code"], "tray_service_outcome_unknown")


class WorkbenchPhase3OpsApiTests(TeamUp20WorkbenchApiTests):
    def test_rewire_upgrade_status_and_tray_focus_endpoints(self):
        server, origin, _, _ = self._start_server()
        port = server.server_port
        headers = {"Host": f"127.0.0.1:{port}", "Origin": origin, "Sec-Fetch-Site": "same-origin"}

        st1, raw1, hdr1 = self._req(port, "GET", "/api/ops/rewire-status", headers=headers)
        self.assertEqual(st1, 200)
        self.assertEqual(hdr1.get("Cache-Control"), "no-store")
        self.assertEqual(json.loads(raw1)["schema"], "teamup.host_rewire_status.v1")

        st2, raw2, hdr2 = self._req(port, "GET", "/api/ops/upgrade-status", headers=headers)
        self.assertEqual(st2, 200)
        self.assertEqual(hdr2.get("Cache-Control"), "no-store")
        self.assertEqual(json.loads(raw2)["schema"], "teamup.upgrade_status.v1")

        st3, raw3, _ = self._req(
            port,
            "POST",
            "/api/ops/tray-focus",
            body={"action": "focus_approval"},
            headers={**headers, "Content-Type": "application/json"},
        )
        self.assertEqual(st3, 200)
        self.assertFalse(json.loads(raw3)["ok"])
        self.assertEqual(json.loads(raw3)["reason"], "untrusted_window_identity")


if __name__ == "__main__":
    unittest.main()
