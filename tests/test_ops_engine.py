"""Unit tests for Phase 3 Zero-CLI self-service operations engine and TeamUpOps.ps1."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from trisession import ops_engine


REPO_ROOT = Path(__file__).resolve().parents[1]
TEAMUP_OPS_PS1 = REPO_ROOT / "scripts" / "TeamUpOps.ps1"


class OpsEngineTests(unittest.TestCase):
    def test_allocate_unique_tag_avoids_all_program_data_and_key_collisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            program_data = Path(tmp)
            # Populate every collision shape in ProgramData
            (program_data / "TeamUpR9SixProd-a1b2c3d4").mkdir()
            (program_data / "TeamUpR9SixProd-b2c3d4e5-retired").mkdir()
            (program_data / "TeamUpR9SixTest-c3d4e5f6").mkdir()
            (program_data / "TeamUpR9SixProdPrep-d4e5f607").mkdir()
            (program_data / "TeamUpR9SixTestPrep-e5f60718").mkdir()

            existing_keys = {
                "teamup-kimiwork-receipt-f6071829",
                "teamup-codex-acceptor-0718293a",
                "DEP-SIX-PROD-18293a4b",
                r"\\.\pipe\teamup-r9-six-293a4b5c",
            }
            colliding = {
                "a1b2c3d4",
                "b2c3d4e5",
                "c3d4e5f6",
                "d4e5f607",
                "e5f60718",
                "f6071829",
                "0718293a",
                "18293a4b",
                "293a4b5c",
            }

            # Preferred tag that collides must NOT be returned
            for bad in sorted(colliding):
                allocated = ops_engine.allocate_unique_tag(
                    program_data, preferred_tag=bad, existing_keys=existing_keys
                )
                self.assertRegex(allocated, r"^[a-f0-9]{8}$")
                self.assertNotIn(allocated, colliding)

            # Valid unused preferred tag (uppercase normalized to lowercase) is accepted
            preferred = ops_engine.allocate_unique_tag(
                program_data, preferred_tag="ABCDEF12", existing_keys=existing_keys
            )
            self.assertEqual(preferred, "abcdef12")

            # Forced collision on every attempt must raise cleanly rather than loop forever
            with patch("trisession.ops_engine.secrets.token_hex", return_value="a1b2c3d4"):
                with self.assertRaises(RuntimeError):
                    ops_engine.allocate_unique_tag(
                        program_data, preferred_tag="b2c3d4e5", existing_keys=existing_keys, max_attempts=5
                    )

    def test_allocate_unique_tag_handles_missing_program_data_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "does-not-exist"
            tag = ops_engine.allocate_unique_tag(missing_dir)
            self.assertRegex(tag, r"^[a-f0-9]{8}$")

    def test_plan_retirement_classifies_lock_holders_and_ignores_unrelated_processes(self):
        root = Path(r"C:\ProgramData\TeamUpR9SixProd-3a801cb0")
        processes = [
            # System & unrelated desktop processes that MUST NEVER be touched
            {"ProcessId": 4, "Name": "System", "ExecutablePath": "", "CommandLine": ""},
            {
                "ProcessId": 1001,
                "Name": "explorer.exe",
                "ExecutablePath": r"C:\Windows\explorer.exe",
                "CommandLine": r"C:\Windows\explorer.exe",
            },
            {
                "ProcessId": 1002,
                "Name": "opencode-cli.exe",
                "ExecutablePath": r"C:\Users\alice\AppData\Local\opencode\opencode-cli.exe",
                "CommandLine": r"opencode-cli.exe --workspace C:\Users\alice\other-repo",
            },
            {
                "ProcessId": 1003,
                "Name": "python.exe",
                "ExecutablePath": r"C:\ProgramData\TeamUpR9SixProd-deadbeef\public\client\runtime\python.exe",
                "CommandLine": r'"C:\ProgramData\TeamUpR9SixProd-deadbeef\public\client\window\kimi_board.py"',
            },
            # Target deployment lock holders
            {
                "ProcessId": 2001,
                "Name": "python.exe",
                "ExecutablePath": r"C:\ProgramData\TeamUpR9SixProd-3a801cb0\public\client\runtime\python.exe",
                "CommandLine": r'"C:\ProgramData\TeamUpR9SixProd-3a801cb0\public\client\scripts\headless_desktop.py" --public "C:\ProgramData\TeamUpR9SixProd-3a801cb0\public"',
            },
            {
                "ProcessId": 2002,
                "Name": "python.exe",
                "ExecutablePath": r"C:\ProgramData\TeamUpR9SixProd-3a801cb0\public\client\runtime\python.exe",
                "CommandLine": r'"C:\ProgramData\TeamUpR9SixProd-3a801cb0\public\client\window\kimi_board.py" --shared-config-dir "C:\ProgramData\TeamUpR9SixProd-3a801cb0\public"',
            },
            {
                "ProcessId": 2003,
                "Name": "opencode-cli.exe",
                "ExecutablePath": r"C:\Users\alice\AppData\Local\opencode\opencode-cli.exe",
                "CommandLine": r'opencode-cli.exe --config "C:\ProgramData\TeamUpR9SixProd-3a801cb0\public\opencode-config.json" --token secret-abc',
            },
            {
                "ProcessId": 2004,
                "Name": "python.exe",
                "ExecutablePath": r"C:\ProgramData\TeamUpR9SixProd-3a801cb0\public\client\runtime\python.exe",
                "CommandLine": r'"C:\ProgramData\TeamUpR9SixProd-3a801cb0\public\client\scripts\opencode_pipe_entry.py" "C:\ProgramData\TeamUpR9SixProd-3a801cb0\public"',
            },
            {
                "ProcessId": 2005,
                "Name": "node.exe",
                "ExecutablePath": r"C:\Program Files\DSH\node.exe",
                "CommandLine": r'node.exe dsh-host-bridge --state "C:\ProgramData\TeamUpR9SixProd-3a801cb0\public\dsh-runtime"',
            },
            {
                "ProcessId": 2006,
                "Name": "python.exe",
                "ExecutablePath": r"C:\ProgramData\TeamUpR9SixProd-3a801cb0\package\runtime\python.exe",
                "CommandLine": r'"C:\ProgramData\TeamUpR9SixProd-3a801cb0\package\scripts\shared_service.py" coordinator --root "C:\ProgramData\TeamUpR9SixProd-3a801cb0"',
            },
        ]
        listeners = [
            {"LocalAddress": "127.0.0.1", "LocalPort": 8766, "OwningProcess": 2002, "role": "kimi_board"},
            {"LocalAddress": "127.0.0.1", "LocalPort": 51234, "OwningProcess": 2005, "role": "dsh_bridge", "tag": "3a801cb0"},
            {"LocalAddress": "127.0.0.1", "LocalPort": 59999, "OwningProcess": 1001, "role": "unrelated"},
        ]

        plan = ops_engine.plan_retirement(root, processes, listeners)
        self.assertEqual(
            plan["orderedPhases"],
            [
                "stop_plugin_components",
                "stop_services",
                "stop_child_pids",
                "seal_worktrees",
                "rename_to_retired",
            ],
        )
        self.assertEqual([s["phase"] for s in plan["steps"]], plan["orderedPhases"])

        classified_pids = {h["pid"] for h in plan["lockHolders"]}
        self.assertEqual(classified_pids, {2001, 2002, 2003, 2004, 2005, 2006})
        # Unrelated processes excluded
        for forbidden in (4, 1001, 1002, 1003):
            self.assertNotIn(forbidden, classified_pids)

        by_pid = {h["pid"]: h for h in plan["lockHolders"]}
        self.assertEqual(by_pid[2001]["component"], "headless_desktop")
        self.assertEqual(by_pid[2002]["component"], "kimi_board")
        self.assertEqual(by_pid[2003]["component"], "opencode_cli")
        self.assertEqual(by_pid[2004]["component"], "opencode_pipe")
        self.assertEqual(by_pid[2005]["component"], "dsh_bridge")
        self.assertEqual(by_pid[2006]["component"], "service_worker")

        # Secret token on CLI must be redacted
        self.assertNotIn("secret-abc", by_pid[2003]["commandLineRedacted"])
        self.assertIn("[REDACTED]", by_pid[2003]["commandLineRedacted"])

        self.assertEqual(plan["stop_child_pids"]["pids"], [2003])
        self.assertEqual(plan["rename_to_retired"]["retiredRoot"], r"C:\ProgramData\TeamUpR9SixProd-3a801cb0-retired")

    def test_plan_retirement_ignores_foreign_dsh_listeners_and_same_leaf_folders(self):
        root = Path(r"C:\ProgramData\TeamUpR9SixProd-3a801cb0")
        processes = [
            # Foreign DSH bridge process without path/tag match to 3a801cb0
            {
                "ProcessId": 3001,
                "Name": "node.exe",
                "ExecutablePath": r"C:\Program Files\DSH\node.exe",
                "CommandLine": r'node.exe dsh-host-bridge --state "C:\ProgramData\TeamUpR9SixProd-deadbeef\public\dsh-runtime"',
            },
            # Foreign DSH bridge listener without root/tag/port match (even if cmd lacks path)
            {
                "ProcessId": 3002,
                "Name": "node.exe",
                "ExecutablePath": r"C:\Program Files\DSH\node.exe",
                "CommandLine": "node.exe dsh-host-bridge --port 59998",
            },
            # Unrelated folder with the exact same leaf name under another parent
            {
                "ProcessId": 3003,
                "Name": "python.exe",
                "ExecutablePath": r"D:\scratch\TeamUpR9SixProd-3a801cb0\python.exe",
                "CommandLine": r'"D:\scratch\TeamUpR9SixProd-3a801cb0\notes_viewer.py"',
            },
            # Retired deployment directory must NOT match the active root
            {
                "ProcessId": 3004,
                "Name": "python.exe",
                "ExecutablePath": r"C:\ProgramData\TeamUpR9SixProd-3a801cb0-retired\package\runtime\python.exe",
                "CommandLine": r'"C:\ProgramData\TeamUpR9SixProd-3a801cb0-retired\package\scripts\shared_service.py"',
            },
            # Target deployment bridge matched strictly via bridge_port
            {
                "ProcessId": 3005,
                "Name": "node.exe",
                "ExecutablePath": r"C:\Program Files\DSH\node.exe",
                "CommandLine": "node.exe worker.js",
            },
        ]
        listeners = [
            {"LocalAddress": "127.0.0.1", "LocalPort": 59997, "OwningProcess": 3001, "role": "dsh_bridge", "tag": "deadbeef"},
            {"LocalAddress": "127.0.0.1", "LocalPort": 59998, "OwningProcess": 3002, "role": "dsh_bridge"},
            {"LocalAddress": "127.0.0.1", "LocalPort": 51234, "OwningProcess": 3005, "role": "dsh_bridge"},
        ]

        plan = ops_engine.plan_retirement(root, processes, listeners, bridge_port=51234)
        classified_pids = {h["pid"] for h in plan["lockHolders"]}
        self.assertEqual(classified_pids, {3005})
        for foreign in (3001, 3002, 3003, 3004):
            self.assertNotIn(foreign, classified_pids)
        self.assertEqual(plan["lockHolders"][0]["component"], "dsh_bridge")

    def test_extract_tag_handles_case_insensitive_dirs_and_retired_svc_pipe_suffixes(self):
        with tempfile.TemporaryDirectory() as tmp:
            program_data = Path(tmp)
            (program_data / "teamupr9sixprod-A1B2C3D4-RETIRED-20261130").mkdir()
            (program_data / "TeamUpR9SixTestPrep-b2c3d4e5-retired").mkdir()
            existing_keys = {
                "teamup-codex-acceptor-c3d4e5f6-retired-20261130",
                "teamup-r9-six-d4e5f607-pipe",
                "teamup-e5f60718-svc",
                "acct_f6071829-retired-20261130",
            }
            colliding = {"a1b2c3d4", "b2c3d4e5", "c3d4e5f6", "d4e5f607", "e5f60718", "f6071829"}
            for key in existing_keys:
                self.assertIn(ops_engine._extract_tag_from_key(key), colliding)
            self.assertEqual(
                ops_engine._extract_tag_from_key("teamupr9sixprod-A1B2C3D4-RETIRED-20261130"),
                "a1b2c3d4",
            )
            for bad in colliding:
                allocated = ops_engine.allocate_unique_tag(
                    program_data, preferred_tag=bad, existing_keys=existing_keys
                )
                self.assertNotIn(allocated, colliding)

    def test_host_self_check_validates_all_six_hosts_and_never_leaks_secrets(self):
        secret_proof = "deadbeef" * 8
        bridge_tok = "cafebabe" * 8
        host_configs = {
            "codex": {"present": True, "acceptor_registered": True, "connectionProof": secret_proof},
            "antigravity": {"present": True, "pipe_ok": True, "binding_verified": True},
            "opencode": {"plugins": [{"options": {"enabled": False}}], "token": bridge_tok},
            "kimicode": {"present": True, "pin_ok": False, "error": f"token={bridge_tok} pin mismatch"},
            "kimiwork": None,
            "dsh": {
                "guard": {"sharedLedgerPilot": True, "targetSessionId": "DSH-123"},
                "bridge": {"tls_required": True, "bridge_token": bridge_tok},
                "disabled": True,
            },
        }

        report = ops_engine.host_self_check(host_configs)
        self.assertEqual(
            set(report["hosts"].keys()),
            {"codex", "antigravity", "opencode", "kimicode", "kimiwork", "dsh"},
        )
        self.assertEqual(report["hosts"]["codex"]["status"], "ready")
        self.assertEqual(report["hosts"]["antigravity"]["status"], "ready")
        self.assertEqual(report["hosts"]["opencode"]["status"], "needs_attention")
        self.assertEqual(report["hosts"]["kimicode"]["status"], "needs_attention")
        self.assertEqual(report["hosts"]["kimiwork"]["status"], "missing")
        self.assertEqual(report["hosts"]["dsh"]["status"], "needs_attention")
        self.assertFalse(report["summary"]["all_ready"])
        self.assertEqual(report["summary"]["ready"], 2)
        self.assertEqual(report["summary"]["needs_attention"], 3)
        self.assertEqual(report["summary"]["missing"], 1)

        serialized = json.dumps(report)
        self.assertNotIn(secret_proof, serialized)
        self.assertNotIn(bridge_tok, serialized)

    def test_build_ops_status_card_redacts_secrets_and_computes_status(self):
        secret_hex = "0123456789abcdef" * 4
        hosts = ops_engine.host_self_check({
            "codex": {"present": True},
            "antigravity": {"present": True},
            "opencode": {"present": True},
            "kimicode": {"present": True},
            "kimiwork": {"present": True},
            "dsh": {"present": True},
        })
        card = ops_engine.build_ops_status_card(
            deployment_id="DEP-SIX-PROD-3a801cb0",
            ledger_id="LEDGER-SIX-PROD-3a801cb0",
            services_ok=True,
            host_summary=hosts,
            lock_holders=[
                {
                    "pid": 4242,
                    "name": "opencode-cli.exe",
                    "component": "opencode_cli",
                    "phase": "stop_child_pids",
                    "commandLineRedacted": f"opencode-cli --credential {secret_hex}",
                    "token": secret_hex,
                }
            ],
        )
        self.assertTrue(card["redacted"])
        self.assertEqual(card["displayMode"], "medium_il_readonly")
        self.assertEqual(card["overallStatus"], "locked")
        self.assertEqual(card["lockCount"], 1)
        serialized = json.dumps(card)
        self.assertNotIn(secret_hex, serialized)
        self.assertIn("[REDACTED]", serialized)

        healthy_card = ops_engine.build_ops_status_card(
            deployment_id="DEP-SIX-PROD-3a801cb0",
            ledger_id="LEDGER-SIX-PROD-3a801cb0",
            services_ok=True,
            host_summary=hosts,
            lock_holders=[],
        )
        self.assertEqual(healthy_card["overallStatus"], "healthy")

    def test_teamup_ops_ps1_parses_cleanly_and_enforces_safety_guards(self):
        self.assertTrue(TEAMUP_OPS_PS1.is_file(), f"Missing {TEAMUP_OPS_PS1}")
        content = TEAMUP_OPS_PS1.read_text(encoding="utf-8")
        # Verify required actions and safety guards exist in script
        for action in ("Status", "Install", "Upgrade", "Retire", "Start", "Stop", "Heal"):
            self.assertIn(action, content)
        self.assertIn("$PID", content)
        self.assertIn("explorer.exe", content)
        self.assertIn("$PSCommandPath", content)

        shells = [s for s in ("powershell.exe", "pwsh") if shutil.which(s)]
        self.assertTrue(shells, "Neither powershell.exe nor pwsh found to parse TeamUpOps.ps1")
        for shell in shells:
            with self.subTest(shell=shell):
                script = (
                    "$errors = $null; $tokens = $null; "
                    f"$null = [System.Management.Automation.Language.Parser]::ParseFile('{TEAMUP_OPS_PS1}', [ref]$tokens, [ref]$errors); "
                    "if ($errors.Count -gt 0) { $errors | ForEach-Object { Write-Error $_.ToString() }; exit 1 }"
                )
                proc = subprocess.run(
                    [shell, "-NoProfile", "-NonInteractive", "-Command", script],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, msg=f"{shell} parse failed: {proc.stderr}\n{proc.stdout}")

        # Verify behavioral fixes in TeamUpOps.ps1 via PowerShell AST / function invocation
        self.assertIn("ConvertTo-Win32Arg", content)
        self.assertIn("Assert-NotReparsePoint", content)
        self.assertIn("ParentProcessId", content)
        self.assertIn("powershell.exe", content)
        self.assertIn("pwsh.exe", content)
        self.assertIn("action_required", content)
        self.assertIn("preload", content)
        for token in ("writeAccessRevoked", "ImagePath", "Remove-LocalUser", "ManifestSha256", "LauncherSha256"):
            self.assertIn(token, content)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dep_root = tmp_path / "TeamUpR9SixProd-3a801cb0"
            (dep_root / "public" / "preload").mkdir(parents=True)
            (dep_root / "signer-package" / "scripts").mkdir(parents=True)
            (dep_root / "public" / "coordinator-client.json").write_text("{}", encoding="utf-8")
            (dep_root / "public" / "preload" / "opencode-config.json").write_text("{}", encoding="utf-8")
            (dep_root / "signer-package" / "scripts" / "codex_final_pilot.py").write_text("", encoding="utf-8")
            (dep_root / "public" / "preload" / "teamupagr9pilot").mkdir()
            (dep_root / "public" / "preload" / "teamupagr9pilot" / "manifest.json").write_text("{}", encoding="utf-8")
            (dep_root / "public" / "preload" / "kimicode").mkdir()
            (dep_root / "public" / "preload" / "kimicode" / "kimi.plugin.json").write_text("{}", encoding="utf-8")
            (dep_root / "public" / "preload" / "kimiwork").mkdir()
            (dep_root / "public" / "preload" / "kimiwork" / "kimi.plugin.json").write_text("{}", encoding="utf-8")
            (dep_root / "public" / "dsh-shared-config.json").write_text("{}", encoding="utf-8")

            bundle_dir = tmp_path / "bundle"
            bundle_dir.mkdir()
            manifest_file = bundle_dir / "manifest.json"
            launcher_file = bundle_dir / "Start-SixHostSharedPilot.ps1"
            runtime_file = tmp_path / "runtime.zip"
            manifest_file.write_text('{"production":true,"tag":"abcdef12"}', encoding="utf-8")
            launcher_file.write_text("Write-Output 'ok'", encoding="utf-8")
            runtime_file.write_bytes(b"runtime-bytes")

            shell = shells[0]
            ps_check = rf"""
$src = Get-Content -LiteralPath '{TEAMUP_OPS_PS1}' -Raw
$ast = [System.Management.Automation.Language.Parser]::ParseInput($src, [ref]$null, [ref]$null)
$fnDefs = $ast.FindAll({{ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }}, $false)
foreach ($fn in $fnDefs) {{
    if ($fn.Name -in @('ConvertTo-Win32Arg', 'Test-PathReferencesRoot', 'Get-RedactedHostReadiness', 'Assert-NotReparsePoint', 'Test-TeamUpInstallPrerequisites')) {{
        . ([scriptblock]::Create($fn.Extent.Text))
    }}
}}
$quoted = ConvertTo-Win32Arg 'D:\my bundle\'
if ($quoted -ne '"D:\my bundle\\"') {{ throw "Bad Win32 quoting: $quoted" }}
$quotedNoSpace = ConvertTo-Win32Arg 'D:\bundle\'
if ($quotedNoSpace -ne 'D:\bundle\') {{ throw "Unexpected quoting: $quotedNoSpace" }}
if (Test-PathReferencesRoot 'D:\scratch\TeamUpR9SixProd-3a801cb0\x.py' '{dep_root}' 'TeamUpR9SixProd-3a801cb0') {{
    throw 'False match on unrelated leaf folder'
}}
if (-not (Test-PathReferencesRoot '"{dep_root}\public\client\kimi_board.py"' '{dep_root}' 'TeamUpR9SixProd-3a801cb0')) {{
    throw 'Missed exact root reference'
}}
$readiness = Get-RedactedHostReadiness '{dep_root}'
if ($readiness['opencode'].status -ne 'ready') {{
    throw ('Expected opencode ready via public\preload\opencode-config.json, got: ' + $readiness['opencode'].status)
}}
$mSha = (Get-FileHash -LiteralPath '{manifest_file}' -Algorithm SHA256).Hash
$lSha = (Get-FileHash -LiteralPath '{launcher_file}' -Algorithm SHA256).Hash
$ok = Test-TeamUpInstallPrerequisites -BundlePath '{bundle_dir}' -RuntimeArchivePath '{runtime_file}' -ExpectedManifestSha256 $mSha -ExpectedLauncherSha256 $lSha
if ($ok.ManifestObj.tag -ne 'abcdef12') {{ throw 'Unexpected tag from prereq' }}
$failedMissingPin = $false
try {{ $null = Test-TeamUpInstallPrerequisites -BundlePath '{bundle_dir}' -RuntimeArchivePath '{runtime_file}' -ExpectedManifestSha256 '' -ExpectedLauncherSha256 $lSha }} catch {{ $failedMissingPin = $true }}
if (-not $failedMissingPin) {{ throw 'Missing external pin was not rejected' }}
$failedBadLauncherPin = $false
try {{ $null = Test-TeamUpInstallPrerequisites -BundlePath '{bundle_dir}' -RuntimeArchivePath '{runtime_file}' -ExpectedManifestSha256 $mSha -ExpectedLauncherSha256 ('0' * 64) }} catch {{ $failedBadLauncherPin = $true }}
if (-not $failedBadLauncherPin) {{ throw 'Bad launcher pin was not rejected' }}
"""
            proc = subprocess.run(
                [shell, "-NoProfile", "-NonInteractive", "-Command", ps_check],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"PS helper check failed: {proc.stderr}\n{proc.stdout}")


if __name__ == "__main__":
    unittest.main()
