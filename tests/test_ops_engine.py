"""Unit tests for Phase 3 Zero-CLI self-service operations engine and TeamUpOps.ps1."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

from trisession import ops_engine


REPO_ROOT = Path(__file__).resolve().parents[1]
TEAMUP_OPS_PS1 = REPO_ROOT / "scripts" / "TeamUpOps.ps1"
TEAMUP_SERVICE_CONTROL_PS1 = REPO_ROOT / "scripts" / "TeamUpServiceControl.ps1"


class OpsEngineTests(unittest.TestCase):
    def test_production_retirement_preserves_the_approved_queue_and_active_task(self):
        from scripts import six_host_shared_pilot as pilot

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp).resolve()
            real = state / "real"
            real.mkdir()
            policy = {
                "state_root": str(state), "service_sid": "fixture",
                "deployment_id": "DEP-SIX-PROD-00000000", "ledger_instance_id": "LEDGER-SIX-PROD-00000000",
            }
            with closing(sqlite3.connect(real / "hub.sqlite3")) as db:
                db.executescript(
                    "CREATE TABLE ledger_meta(id INTEGER,deployment_id,ledger_instance_id);"
                    "CREATE TABLE tasks(status); CREATE TABLE shared_task_drafts(state);"
                )
                db.execute("INSERT INTO ledger_meta VALUES (1,?,?)",
                           (policy["deployment_id"], policy["ledger_instance_id"]))
                db.commit()
                with patch("trisession.admin_auth.verify_protected_path", return_value=True):
                    pilot._verify_no_queued_retirement(policy)
                    db.execute("INSERT INTO shared_task_drafts VALUES ('queued')")
                    db.commit()
                    with self.assertRaisesRegex(PermissionError, "retirement_approved_queue_retained"):
                        pilot._verify_no_queued_retirement(policy)
                    db.execute("UPDATE shared_task_drafts SET state='committed'")
                    db.execute("INSERT INTO tasks VALUES ('collecting')")
                    db.commit()
                    with self.assertRaisesRegex(PermissionError, "retirement_active_task"):
                        pilot._verify_no_queued_retirement(policy)

    def test_ps51_desktop_process_match_accepts_trailing_whitespace(self):
        shell = shutil.which("powershell.exe")
        self.assertIsNotNone(shell, "Windows PowerShell 5.1 is required")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "TeamUpR9SixProd-daed0590"
            (root / "public").mkdir(parents=True)
            (root / "public" / "headless-runner.json").write_text("{}", encoding="utf-8")
            env = dict(os.environ, TEAMUP_SERVICE_FIXTURE_ROOT=str(root),
                       TEAMUP_SERVICE_FIXTURE_SCRIPT=str(TEAMUP_SERVICE_CONTROL_PS1))
            ps = r"""
$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSVersion.Major -ne 5 -or $PSVersionTable.PSVersion.Minor -ne 1) {
    throw 'Wrong PowerShell version'
}
$full = $env:TEAMUP_SERVICE_FIXTURE_ROOT
$desktopSession = 5
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    $env:TEAMUP_SERVICE_FIXTURE_SCRIPT, [ref]$null, [ref]$parseErrors
)
if ($parseErrors) { throw $parseErrors[0] }
foreach ($statement in $ast.EndBlock.Statements) {
    $source = $statement.Extent.Text
    $assignment = $statement -is [System.Management.Automation.Language.AssignmentStatementAst] -and
        $statement.Left.Extent.Text -in @('$boardRoot', '$boardPython', '$headlessConfig',
                                        '$leadPinsConfig', '$boardArgs', '$headlessArgs')
    $leadConfig = $statement -is [System.Management.Automation.Language.IfStatementAst] -and
        $source.Contains("' --enable-pinned-lead-cli'")
    $matcher = $statement -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $statement.Name -in @('Get-TeamUpBoard', 'Get-TeamUpHeadless')
    if ($assignment -or $leadConfig -or $matcher) {
        . ([scriptblock]::Create($source))
    }
}
if (-not $boardArgs.EndsWith(' --detach-console --enable-pinned-lead-cli')) {
    throw 'Did not exercise the production board argument list'
}
function Get-CimInstance([string]$ClassName, [string]$Filter) {
    if ($ClassName -ne 'Win32_Process' -or $Filter -ne "Name='python.exe' AND SessionId=$desktopSession") {
        throw 'Unexpected scope for desktop process list'
    }
    $candidates
}
foreach ($mode in @('Board', 'Headless')) {
    $matchArgs = if ($mode -eq 'Board') { $boardArgs } else { $headlessArgs }
    $commandLine = '"' + $boardPython + '" ' + $matchArgs
    $candidates = @(
        [pscustomobject]@{ ProcessId=1; ExecutablePath=$boardPython; CommandLine=$commandLine }
        [pscustomobject]@{ ProcessId=2; ExecutablePath=$boardPython; CommandLine=($commandLine + '   ' + [char]9 + '  ') }
        [pscustomobject]@{ ProcessId=3; ExecutablePath=$boardPython; CommandLine=($commandLine + ' --extra ') }
        [pscustomobject]@{ ProcessId=4; ExecutablePath='C:\unrelated\python.exe'; CommandLine=$commandLine }
        [pscustomobject]@{ ProcessId=5; ExecutablePath=$boardPython; CommandLine=$null }
    )
    $matched = @(& ('Get-TeamUp' + $mode))
    if (($matched.ProcessId -join ',') -ne '1,2') {
        throw ($mode + ' match returned PIDs ' + ($matched.ProcessId -join ','))
    }
}
"""
            proc = subprocess.run(
                [shell, "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, env=env, text=True, timeout=30, check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"{proc.stderr}\n{proc.stdout}")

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

        # Let each PowerShell discover the modules for its own runtime.
        ps_env = {name: value for name, value in os.environ.items() if name.upper() != "PSMODULEPATH"}
        shells = []
        ps51_default = Path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
        if ps51_default.is_file():
            shells.append(str(ps51_default))
        else:
            ps_path = shutil.which("powershell.exe")
            if ps_path:
                shells.append(ps_path)
        pwsh_path = shutil.which("pwsh")
        if pwsh_path:
            shells.append(pwsh_path)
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
                    capture_output=True, env=ps_env,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, msg=f"{shell} parse failed: {proc.stderr}\n{proc.stdout}")

        # Verify behavioral fixes in TeamUpOps.ps1 via PowerShell AST / function invocation
        self.assertIn("ConvertTo-Win32Arg", content)
        self.assertIn("Assert-NotReparsePoint", content)
        self.assertIn("ParentProcessId", content)
        self.assertIn("powershell.exe", content)
        self.assertIn("action_required", content)
        self.assertIn("preload", content)
        for token in (
            "writeAccessRevoked", "ImagePath", "Remove-LocalUser", "ManifestSha256",
            "LauncherSha256", "SelfSha256", "ActiveTag", "New-ElevatedBootstrapScript",
            "Read-VerifiedFileBytes", "Assert-TrustedProtectedPath", "Resolve-ActionTargets",
        ):
            self.assertIn(token, content)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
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
            launcher_file.write_text(
                "param([string]$Tag,[string]$Bundle,[string]$ManifestSha256,[string]$RuntimeArchive,[switch]$InstallProduction)\n"
                "Write-Output ('LAUNCHER_RAN:' + $Tag)\n",
                encoding="utf-8",
            )
            runtime_file.write_bytes(b"runtime-bytes")

            base_0 = tmp_path / "pd_0"
            base_0.mkdir()
            base_1 = tmp_path / "pd_1"
            (base_1 / "TeamUpR9SixProd-f38cb407").mkdir(parents=True)
            base_2 = tmp_path / "pd_2"
            (base_2 / "TeamUpR9SixProd-f38cb407").mkdir(parents=True)
            (base_2 / "TeamUpR9SixProd-11223344").mkdir(parents=True)

            target_wrapper = tmp_path / "wrapper.ps1"
            target_wrapper.write_text("param([string]$Action,[switch]$ElevatedAttempt,[string]$ScriptPath,[string]$SelfSha256)\nWrite-Output ('WRAPPER_RAN:' + $Action + ':' + [bool]$ElevatedAttempt)\n", encoding="utf-8")

            shell = shells[0]
            ps_check = rf"""
$ErrorActionPreference = 'Stop'
$TrustedInstallSids = @('S-1-5-32-544','S-1-5-18','S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464')
$ProgramData = [Environment]::GetFolderPath('CommonApplicationData')
$src = Get-Content -LiteralPath '{TEAMUP_OPS_PS1}' -Raw
$ast = [System.Management.Automation.Language.Parser]::ParseInput($src, [ref]$null, [ref]$null)
$fnDefs = $ast.FindAll({{ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }}, $false)
$neededFns = @(
    'Get-BytesSha256', 'ConvertTo-PsSingleQuoted', 'ConvertTo-Win32Arg', 'Test-IsAdministrator',
    'Test-PathReferencesRoot', 'Get-RedactedHostReadiness', 'Get-TeamUpStatusCard',
    'Assert-NotReparsePoint', 'Assert-NoReparseAncestors', 'Assert-SafeProgramData',
    'Read-VerifiedFileBytes', 'Test-TrustedAclDescriptors',
    'Assert-TrustedProtectedPath', 'Test-TeamUpInstallPrerequisites', 'Get-UsedPilotTags',
    'New-UniquePilotTag', 'Resolve-ActiveProductionRoot', 'Resolve-ActionTargets',
    'New-ElevatedBootstrapScript', 'Invoke-TeamUpHeal'
)
foreach ($fn in $fnDefs) {{
    if ($fn.Name -in $neededFns) {{
        . ([scriptblock]::Create($fn.Extent.Text))
    }}
}}
# Ensure helpers do not depend on Get-FileHash module autoload
function Get-FileHash {{ throw 'Get-FileHash must not be called by verified-bytes helpers' }}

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

# 1. PowerShell 5.1 HashSet must NOT be unwrapped for 0, 1, or 2+ entries
foreach ($bd in @('{base_0}', '{base_1}', '{base_2}')) {{
    $hs = Get-UsedPilotTags -BaseDir $bd -SkipSystemProbes
    if ($null -eq $hs -or $hs.GetType().Name -ne 'HashSet`1') {{
        throw ('HashSet was unwrapped for ' + $bd + ': ' + ($null -eq $hs))
    }}
    [void]$hs.Add('deadbeef')
    if (-not $hs.Contains('deadbeef')) {{ throw 'HashSet Add/Contains failed' }}
}}
$tag0 = New-UniquePilotTag -PreferredTag 'abcdef12' -BaseDir '{base_0}' -SkipSystemProbes
if ($tag0 -cne 'abcdef12') {{ throw 'Unexpected tag0 allocation' }}
$collided1 = $false
try {{ $null = New-UniquePilotTag -PreferredTag 'f38cb407' -BaseDir '{base_1}' -SkipSystemProbes }} catch {{ $collided1 = $true }}
if (-not $collided1) {{ throw '1-tag HashSet did not reject colliding tag' }}
$collided2 = $false
try {{ $null = New-UniquePilotTag -PreferredTag '11223344' -BaseDir '{base_2}' -SkipSystemProbes }} catch {{ $collided2 = $true }}
if (-not $collided2) {{ throw '2-tag HashSet did not reject colliding tag' }}
$tag2 = New-UniquePilotTag -PreferredTag 'abcdef12' -BaseDir '{base_2}' -SkipSystemProbes
if ($tag2 -cne 'abcdef12') {{ throw 'Failed to allocate fresh tag on 2-dir base' }}

# 2. Install/Upgrade target separation: new -Tag must NOT hide existing deployment
$tInstall = Resolve-ActionTargets -ActionName 'Install' -RequestedRoot '' -RequestedActiveTag '' -RequestedTag 'abcdef12' -BaseDir '{base_1}'
if ($tInstall.ActiveRoot -ine '{base_1}\TeamUpR9SixProd-f38cb407' -or $tInstall.NewTag -cne 'abcdef12') {{
    throw 'Install leaked -Tag into active root lookup'
}}
$tUpgrade = Resolve-ActionTargets -ActionName 'Upgrade' -RequestedRoot '' -RequestedActiveTag '' -RequestedTag 'abcdef12' -BaseDir '{base_1}'
if ($tUpgrade.ActiveRoot -ine '{base_1}\TeamUpR9SixProd-f38cb407' -or $tUpgrade.NewTag -cne 'abcdef12') {{
    throw 'Upgrade failed to separate existing deployment from new tag'
}}
$tInstallMissingSelector = Resolve-ActionTargets -ActionName 'Install' -RequestedActiveTag 'abcdef12' -RequestedTag 'abcdef12' -BaseDir '{base_1}'
if ($tInstallMissingSelector.ActiveRoot -ine '{base_1}\TeamUpR9SixProd-f38cb407') {{
    throw 'Install allowed an explicit selector to hide the current deployment'
}}
$tUpgradeExplicit = Resolve-ActionTargets -ActionName 'Upgrade' -RequestedRoot '' -RequestedActiveTag 'f38cb407' -RequestedTag 'abcdef12' -BaseDir '{base_2}'
if ($tUpgradeExplicit.ActiveRoot -ine '{base_2}\TeamUpR9SixProd-f38cb407' -or $tUpgradeExplicit.NewTag -cne 'abcdef12') {{
    throw 'Upgrade with -ActiveTag failed on 2-dir base'
}}

# 3. Single-read verified-bytes manifest + launcher execution (no Get-FileHash)
$mSha = Get-BytesSha256 -Bytes ([IO.File]::ReadAllBytes('{manifest_file}'))
$lSha = Get-BytesSha256 -Bytes ([IO.File]::ReadAllBytes('{launcher_file}'))
$ok = Test-TeamUpInstallPrerequisites -BundlePath '{bundle_dir}' -RuntimeArchivePath '{runtime_file}' -ExpectedManifestSha256 $mSha -ExpectedLauncherSha256 $lSha
if ($ok.ManifestObj.tag -ne 'abcdef12') {{ throw 'Unexpected tag from prereq' }}
$launcherOut = & ([scriptblock]::Create($ok.LauncherText)) -Tag 'abcdef12' -Bundle '{bundle_dir}' -ManifestSha256 $ok.ManifestHash -RuntimeArchive '{runtime_file}' -InstallProduction
if ($launcherOut -cne 'LAUNCHER_RAN:abcdef12') {{ throw ('Unexpected in-memory launcher output: ' + $launcherOut) }}

# 4. Elevation bootstrap binds verified bytes and detects disk tampering
$wSha = Get-BytesSha256 -Bytes ([IO.File]::ReadAllBytes('{target_wrapper}'))
$boot = New-ElevatedBootstrapScript -TargetScriptPath '{target_wrapper}' -ExpectedSha256 $wSha -ForwardParams @{{ Action='Status' }}
$bootOut = & ([scriptblock]::Create($boot))
if ($bootOut -cne 'WRAPPER_RAN:Status:True') {{ throw ('Unexpected bootstrap output: ' + $bootOut) }}
[IO.File]::WriteAllText('{target_wrapper}', "Write-Output 'TAMPERED'", [Text.Encoding]::UTF8)
$tamperBlocked = $false
try {{ $null = & ([scriptblock]::Create($boot)) }} catch {{ if ($_.Exception.Message -like '*Wrapper SHA-256 mismatch*') {{ $tamperBlocked = $true }} }}
if (-not $tamperBlocked) {{ throw 'Modified wrapper was not rejected by verified-bytes bootstrap' }}

# 5. Live Windows ACL + 64-bit mask + InheritOnly + Private ReadOnly Service SID checks
$psSystemBinary = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$tiSid = 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
Assert-TrustedProtectedPath -Path $psSystemBinary -ExtraTrustedSids @($tiSid)

$svcSid = 'S-1-5-21-1000-2000-3000-1001'
$otherSid = 'S-1-5-21-1000-2000-3000-9999'
$creatorOwner = 'S-1-3-0'
$usersSid = 'S-1-5-32-545'
$inheritOnlyProp = [Security.AccessControl.PropagationFlags]::InheritOnly
$noneProp = [Security.AccessControl.PropagationFlags]::None

$realPdItem = Get-Item -LiteralPath $ProgramData -Force
$realPdAcl = Get-Acl -LiteralPath $ProgramData
$pdAncestorDesc = [pscustomobject]@{{
    Path        = $ProgramData
    IsContainer = [bool]$realPdItem.PSIsContainer
    OwnerSid    = $realPdAcl.GetOwner([Security.Principal.SecurityIdentifier]).Value
    AccessRules = @($realPdAcl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
}}
$privDirDesc = [pscustomobject]@{{
    Path        = (Join-Path $ProgramData 'TeamUpR9SixProd-abcdef12\private')
    IsContainer = $true
    OwnerSid    = 'S-1-5-32-544'
    AccessRules = @(
        [pscustomobject]@{{ AccessControlType='Allow'; PropagationFlags=$noneProp; IdentityReference='S-1-5-32-544'; FileSystemRights=0x1F01FFL }},
        [pscustomobject]@{{ AccessControlType='Allow'; PropagationFlags=$noneProp; IdentityReference='S-1-5-18'; FileSystemRights=0x1F01FFL }},
        [pscustomobject]@{{ AccessControlType='Allow'; PropagationFlags=$noneProp; IdentityReference=$svcSid; FileSystemRights=0x1200A9L }}
    )
}}
$privFileDesc = [pscustomobject]@{{
    Path        = (Join-Path $ProgramData 'TeamUpR9SixProd-abcdef12\private\deployment.json')
    IsContainer = $false
    OwnerSid    = 'S-1-5-32-544'
    AccessRules = @(
        [pscustomobject]@{{ AccessControlType='Allow'; PropagationFlags=$noneProp; IdentityReference='S-1-5-32-544'; FileSystemRights=0x1F01FFL }},
        [pscustomobject]@{{ AccessControlType='Allow'; PropagationFlags=$noneProp; IdentityReference='S-1-5-18'; FileSystemRights=0x1F01FFL }},
        [pscustomobject]@{{ AccessControlType='Allow'; PropagationFlags=$noneProp; IdentityReference=$svcSid; FileSystemRights=0x1200A9L }}
    )
}}
# Positive: real C:\ProgramData ancestor + private target with ReadOnly registered coordinator SID passes 64-bit masks & ExactTrust
Test-TrustedAclDescriptors -Descriptors @($pdAncestorDesc, $privDirDesc, $privFileDesc) -Private -ExactTrust -ReadOnlyAllowedSids @($svcSid)

# Positive: synthetic ProgramData with CREATOR OWNER InheritOnly GENERIC_ALL passes as ancestor
$synPdAncestor = [pscustomobject]@{{
    Path        = 'C:\ProgramData'
    IsContainer = $true
    OwnerSid    = 'S-1-5-18'
    AccessRules = @(
        [pscustomobject]@{{ AccessControlType='Allow'; PropagationFlags=$inheritOnlyProp; IdentityReference=$creatorOwner; FileSystemRights=0x10000000L }},
        [pscustomobject]@{{ AccessControlType='Allow'; PropagationFlags=$noneProp; IdentityReference=$usersSid; FileSystemRights=0x1200AFL }}
    )
}}
Test-TrustedAclDescriptors -Descriptors @($synPdAncestor, $privDirDesc) -Private -ExactTrust -ReadOnlyAllowedSids @($svcSid)

# Negative 1: target with writable ACE for non-trusted SID
$badWriteTarget = [pscustomobject]@{{
    Path        = 'C:\ProgramData\TeamUpR9SixProd-abcdef12\public'
    IsContainer = $true
    OwnerSid    = 'S-1-5-32-544'
    AccessRules = @(
        [pscustomobject]@{{ AccessControlType='Allow'; PropagationFlags=$noneProp; IdentityReference=$usersSid; FileSystemRights=0x1301BFL }}
    )
}}
$neg1 = ''
try {{ Test-TrustedAclDescriptors -Descriptors @($synPdAncestor, $badWriteTarget) }} catch {{ $neg1 = $_.Exception.Message }}
if ($neg1 -notlike '*grants unsafe access*') {{ throw ('Expected unsafe access failure for writable target, got: ' + $neg1) }}

# Negative 2: ancestor with DELETE_CHILD / replaceable ACE
$badAncestor = [pscustomobject]@{{
    Path        = 'C:\ProgramData'
    IsContainer = $true
    OwnerSid    = 'S-1-5-18'
    AccessRules = @(
        [pscustomobject]@{{ AccessControlType='Allow'; PropagationFlags=$noneProp; IdentityReference=$usersSid; FileSystemRights=0x1200EFL }}
    )
}}
$neg2 = ''
try {{ Test-TrustedAclDescriptors -Descriptors @($badAncestor, $privDirDesc) }} catch {{ $neg2 = $_.Exception.Message }}
if ($neg2 -notlike '*grants unsafe access*') {{ throw ('Expected unsafe access failure for replaceable ancestor, got: ' + $neg2) }}

# Negative 3: registered coordinator SID granted Modify on private deployment.json
$badSvcWriteDesc = [pscustomobject]@{{
    Path        = $privFileDesc.Path
    IsContainer = $false
    OwnerSid    = 'S-1-5-32-544'
    AccessRules = @(
        [pscustomobject]@{{ AccessControlType='Allow'; PropagationFlags=$noneProp; IdentityReference='S-1-5-32-544'; FileSystemRights=0x1F01FFL }},
        [pscustomobject]@{{ AccessControlType='Allow'; PropagationFlags=$noneProp; IdentityReference=$svcSid; FileSystemRights=0x1301BFL }}
    )
}}
$neg3 = ''
try {{ Test-TrustedAclDescriptors -Descriptors @($synPdAncestor, $privDirDesc, $badSvcWriteDesc) -Private -ExactTrust -ReadOnlyAllowedSids @($svcSid) }} catch {{ $neg3 = $_.Exception.Message }}
if ($neg3 -notlike '*grants unsafe modify access*') {{ throw ('Expected unsafe modify access failure for coordinator SID, got: ' + $neg3) }}

# Negative 4: unapproved user SID granted ReadAndExecute on -Private -ExactTrust target
$badPrivateReader = [pscustomobject]@{{
    Path        = $privFileDesc.Path
    IsContainer = $false
    OwnerSid    = 'S-1-5-32-544'
    AccessRules = @(
        [pscustomobject]@{{ AccessControlType='Allow'; PropagationFlags=$noneProp; IdentityReference='S-1-5-32-544'; FileSystemRights=0x1F01FFL }},
        [pscustomobject]@{{ AccessControlType='Allow'; PropagationFlags=$noneProp; IdentityReference=$otherSid; FileSystemRights=0x1200A9L }}
    )
}}
$neg4 = ''
try {{ Test-TrustedAclDescriptors -Descriptors @($synPdAncestor, $privDirDesc, $badPrivateReader) -Private -ExactTrust -ReadOnlyAllowedSids @($svcSid) }} catch {{ $neg4 = $_.Exception.Message }}
if ($neg4 -notlike '*grants unexpected access*') {{ throw ('Expected unexpected access failure on ExactTrust private target, got: ' + $neg4) }}

# Negative 5: protected container with InheritOnly writable ACE for Users
$badInheritTarget = [pscustomobject]@{{
    Path        = 'C:\ProgramData\TeamUpR9SixProd-abcdef12\package'
    IsContainer = $true
    OwnerSid    = 'S-1-5-32-544'
    AccessRules = @(
        [pscustomobject]@{{ AccessControlType='Allow'; PropagationFlags=$inheritOnlyProp; IdentityReference=$usersSid; FileSystemRights=0x1301BFL }}
    )
}}
$neg5 = ''
try {{ Test-TrustedAclDescriptors -Descriptors @($synPdAncestor, $badInheritTarget) }} catch {{ $neg5 = $_.Exception.Message }}
if ($neg5 -notlike '*grants unsafe access*') {{ throw ('Expected unsafe access failure for InheritOnly writable container ACE, got: ' + $neg5) }}

# Negative 6: ordinary user temp path must fail with Untrusted owner or grants unsafe access (never a type error)
$negTemp = ''
try {{ Assert-TrustedProtectedPath -Path '{tmp_path}' }} catch {{ $negTemp = $_.Exception.Message }}
if ($negTemp -notlike '*Untrusted owner*' -and $negTemp -notlike '*grants unsafe access*') {{
    throw ('Expected ACL rejection on user temp path, got: ' + $negTemp)
}}

$failedMissingPin = $false
try {{ $null = Test-TeamUpInstallPrerequisites -BundlePath '{bundle_dir}' -RuntimeArchivePath '{runtime_file}' -ExpectedManifestSha256 '' -ExpectedLauncherSha256 $lSha }} catch {{ $failedMissingPin = $true }}
if (-not $failedMissingPin) {{ throw 'Missing external pin was not rejected' }}
$failedBadLauncherPin = $false
try {{ $null = Test-TeamUpInstallPrerequisites -BundlePath '{bundle_dir}' -RuntimeArchivePath '{runtime_file}' -ExpectedManifestSha256 $mSha -ExpectedLauncherSha256 ('0' * 64) }} catch {{ $failedBadLauncherPin = $true }}
if (-not $failedBadLauncherPin) {{ throw 'Bad launcher pin was not rejected' }}

# 6. Medium-IL readiness treats missing private signer-package as unverified (not missing),
#    and Status separates healthy runtime processes from stray write-lock holders.
$depPublicOnly = Join-Path '{tmp_path}' 'TeamUpR9SixProd-deadbeef'
$null = New-Item -ItemType Directory -Path (Join-Path $depPublicOnly 'public\preload\teamupagr9pilot') -Force
$null = New-Item -ItemType Directory -Path (Join-Path $depPublicOnly 'public\preload\kimicode') -Force
$null = New-Item -ItemType Directory -Path (Join-Path $depPublicOnly 'public\preload\kimiwork') -Force
[IO.File]::WriteAllText((Join-Path $depPublicOnly 'public\coordinator-client.json'), '{{}}', [Text.Encoding]::UTF8)
[IO.File]::WriteAllText((Join-Path $depPublicOnly 'public\preload\opencode-config.json'), '{{}}', [Text.Encoding]::UTF8)
[IO.File]::WriteAllText((Join-Path $depPublicOnly 'public\preload\teamupagr9pilot\manifest.json'), '{{}}', [Text.Encoding]::UTF8)
[IO.File]::WriteAllText((Join-Path $depPublicOnly 'public\preload\kimicode\kimi.plugin.json'), '{{}}', [Text.Encoding]::UTF8)
[IO.File]::WriteAllText((Join-Path $depPublicOnly 'public\preload\kimiwork\kimi.plugin.json'), '{{}}', [Text.Encoding]::UTF8)
[IO.File]::WriteAllText((Join-Path $depPublicOnly 'public\dsh-shared-config.json'), '{{}}', [Text.Encoding]::UTF8)

if (-not (Test-IsAdministrator)) {{
    $medReadiness = Get-RedactedHostReadiness $depPublicOnly
    if ($medReadiness['codex'].status -ne 'unverified') {{
        throw ('Expected codex unverified under Medium IL, got: ' + $medReadiness['codex'].status)
    }}
}}
$healthyProcs = @(
    [pscustomobject]@{{ ProcessId = 101; Name = 'python.exe'; Component = 'kimi_board'; Phase = 'stop_plugin_components' }},
    [pscustomobject]@{{ ProcessId = 102; Name = 'python.exe'; Component = 'headless_desktop'; Phase = 'stop_plugin_components' }},
    [pscustomobject]@{{ ProcessId = 103; Name = 'python.exe'; Component = 'approval_window'; Phase = 'stop_plugin_components' }},
    [pscustomobject]@{{ ProcessId = 104; Name = 'python.exe'; Component = 'service_worker'; Phase = 'stop_services' }},
    [pscustomobject]@{{ ProcessId = 105; Name = 'node.exe'; Component = 'dsh_bridge'; Phase = 'stop_plugin_components' }}
)
$svcRunning = @{{ TeamUpCoordinator = 'Running'; TeamUpSigner = 'Running'; TeamUpVerifier = 'Missing' }}
$cardHealthy = Get-TeamUpStatusCard -DeploymentRoot '{dep_root}' -Processes $healthyProcs -ServiceStatesOverride $svcRunning -BoardListenerOverride 'verified'
if ($cardHealthy.overallStatus -ne 'healthy' -or $cardHealthy.lockCount -ne 0) {{
    throw ('Healthy runtime components were miscounted as lock holders: ' + $cardHealthy.overallStatus + ' locks=' + $cardHealthy.lockCount)
}}
$noBoard = @($healthyProcs | Where-Object {{ $_.Component -ne 'kimi_board' }})
$cardNoBoard = Get-TeamUpStatusCard -DeploymentRoot '{dep_root}' -Processes $noBoard -ServiceStatesOverride $svcRunning -BoardListenerOverride 'verified'
if ($cardNoBoard.overallStatus -eq 'healthy') {{ throw 'A missing board appeared healthy.' }}
$cardForeignBoard = Get-TeamUpStatusCard -DeploymentRoot '{dep_root}' -Processes $healthyProcs -ServiceStatesOverride $svcRunning -BoardListenerOverride 'foreign'
if ($cardForeignBoard.overallStatus -ne 'action_required') {{ throw 'A foreign listener appeared healthy.' }}
$noApproval = @($healthyProcs | Where-Object {{ $_.Component -ne 'approval_window' }})
$cardNoApproval = Get-TeamUpStatusCard -DeploymentRoot '{dep_root}' -Processes $noApproval -ServiceStatesOverride $svcRunning -BoardListenerOverride 'verified'
if ($cardNoApproval.overallStatus -ne 'unverified' -or $cardNoApproval.approvalWindow.status -ne 'unverified') {{
    throw 'An unobserved approval window appeared healthy.'
}}
if ($cardHealthy.board.status -ne 'running' -or $cardHealthy.desktopRunner.status -ne 'running' -or $cardHealthy.approvalWindow.status -ne 'running') {{
    throw 'Expected board/runner/approvalWindow running in StatusCard'
}}
if ($cardHealthy.handleEvidence.status -ne 'unverified' -or $cardHealthy.handleEvidence.measured -ne $false) {{
    throw 'Expected unverified handleEvidence under Medium IL'
}}
$strayProcs = $healthyProcs + @([pscustomobject]@{{ ProcessId = 202; Name = 'opencode-cli.exe'; Component = 'opencode_cli'; Phase = 'stop_child_pids' }})
$cardLocked = Get-TeamUpStatusCard -DeploymentRoot '{dep_root}' -Processes $strayProcs -ServiceStatesOverride $svcRunning -BoardListenerOverride 'verified'
if ($cardLocked.overallStatus -ne 'locked' -or $cardLocked.lockCount -ne 1 -or $cardLocked.lockHolders[0].component -ne 'opencode_cli') {{
    throw ('Expected locked only on stray opencode_cli, got: ' + $cardLocked.overallStatus + ' count=' + $cardLocked.lockCount)
}}
"""
            proc = subprocess.run(
                [shell, "-NoProfile", "-NonInteractive", "-Command", ps_check],
                capture_output=True, env=ps_env,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"PS helper check failed: {proc.stderr}\n{proc.stdout}")

            # 7. Real script dispatch tests (NO AST extraction): Status, disabled Upgrade (0 retire), disabled Heal
            for sh in shells:
                with self.subTest(real_dispatch=sh):
                    status_proc = subprocess.run(
                        [sh, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                         "-File", str(TEAMUP_OPS_PS1), "-Action", "Status", "-ActiveTag", "00000000", "-Json"],
                        capture_output=True, env=ps_env,
                        text=True,
                        encoding="utf-8",
                        check=False,
                    )
                    self.assertEqual(
                        status_proc.returncode,
                        0,
                        msg=f"Real TeamUpOps.ps1 -Action Status failed on {sh}: {status_proc.stderr}\n{status_proc.stdout}",
                    )
                    card = json.loads(status_proc.stdout)
                    self.assertEqual(card["schema"], "teamup.ops.status.v1")
                    self.assertIn("services", card)
                    self.assertIn("board", card)
                    self.assertIn("desktopRunner", card)
                    self.assertIn("hostProcesses", card)
                    self.assertEqual(card["upgrade"]["state"], "blocked")
                    self.assertFalse(card["upgrade"]["rollbackAvailable"])
                    self.assertEqual(card["handleEvidence"]["status"], "unverified")

                    manifest_pin = hashlib.sha256(manifest_file.read_bytes()).hexdigest()
                    launcher_pin = hashlib.sha256(launcher_file.read_bytes()).hexdigest()
                    for upg_args in (
                        ["-Action", "Upgrade"],
                        ["-Action", "Upgrade", "-Bundle", str(bundle_dir), "-RuntimeArchive", str(runtime_file),
                         "-ManifestSha256", "0" * 64, "-LauncherSha256", "0" * 64],
                        ["-Action", "Upgrade", "-ActiveTag", "f38cb407", "-Tag", "abcdef12",
                         "-Bundle", str(bundle_dir), "-RuntimeArchive", str(runtime_file),
                         "-ManifestSha256", manifest_pin, "-LauncherSha256", launcher_pin],
                    ):
                        upg = subprocess.run(
                            [sh, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                             "-File", str(TEAMUP_OPS_PS1), *upg_args],
                            capture_output=True, env=ps_env,
                            text=True,
                            encoding="utf-8",
                            check=False,
                        )
                        self.assertNotEqual(upg.returncode, 0)
                        err_text = upg.stderr + upg.stdout
                        self.assertIn("upgrade_same_ledger_required", err_text)
                        self.assertNotIn("LAUNCHER_RAN", err_text)

                    heal = subprocess.run(
                        [sh, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                         "-File", str(TEAMUP_OPS_PS1), "-Action", "Heal", "-ActiveTag", "00000000"],
                        capture_output=True, env=ps_env,
                        text=True,
                        encoding="utf-8",
                        check=False,
                    )
                    self.assertNotEqual(heal.returncode, 0)
                    heal_err = heal.stderr + heal.stdout
                    self.assertTrue(
                        "Heal" in heal_err or "Administrator" in heal_err or "SelfSha256" in heal_err,
                        heal_err,
                    )

    def test_health_card_preserves_missing_hosts_and_rejects_untrusted_fields(self):
        for hosts in ({}, ops_engine.host_self_check({})):
            card = ops_engine.build_ops_status_card(deployment_id="DEP", ledger_id="LEDGER", services_ok=True,
                                                   services_verified=True, hosts_verified=True, host_summary=hosts)
            self.assertNotEqual(card["overallStatus"], "healthy")
            self.assertEqual([v["status"] for v in card["hosts"].values()], ["missing"] * 6)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "probe.json"
            dep = "DEP-SIX-PROD-12345678"
            secret = "example-private-string"
            body = {"schema": "teamup.cli_health.v1", "deploymentId": dep, "checkedAt": 990,
                    "roles": {"codex": {"pinVerified": False, "error": secret, "errorCode": secret,
                                        "version": secret, "path": secret},
                              "kimiwork": {"pinVerified": True}, "dsh": {"pinVerified": "false"}}}
            with patch.object(ops_engine.time, "time", return_value=1000):
                path.write_text(json.dumps(body), encoding="utf-8")
                result = ops_engine._read_cli_health_snapshot(dep, path)
                self.assertEqual(set(result["roles"]), {"codex"})
                self.assertEqual(result["verifiedCount"], 0)
                self.assertNotIn(secret, json.dumps(result))
                for fields in ({"checkedAt": 1001}, {"checkedAt": 810}, {"checkedAt": float("nan")},
                               {"checkedAt": 10**400}, {"roles": {}}, {"deploymentId": "other"}):
                    path.write_text(json.dumps({**body, **fields}), encoding="utf-8")
                    self.assertIsNone(ops_engine._read_cli_health_snapshot(dep, path), fields)
                path.write_bytes(b" " * 65537 + json.dumps(body).encode())
                self.assertIsNone(ops_engine._read_cli_health_snapshot(dep, path))

    def test_cli_health_trust_status_and_legacy_are_fail_closed_and_idempotent(self):
        raw = {
            "schema": "teamup.cli_health.v1",
            "deploymentId": "DEP-SIX-PROD-12345678",
            "checkedAt": 1000,
            "roles": {
                "codex": {"pinVerified": False, "status": "ready",
                          "trustMode": "authenticode_publisher", "version": "2.3.4", "pinnedVersion": "1.2.3"},
                "kimicode": {"pinVerified": True, "version": "3.4.5"},
                "antigravity": {"pinVerified": True, "status": "ready", "version": "2.3.4"},
                "dsh": {"pinVerified": False, "status": "needs_review", "trustMode": None,
                        "errorCode": "repin_required", "version": "2.3.4", "pinnedVersion": "2.3.3"},
                "opencode": {"pinVerified": True, "status": "ready", "trustMode": "pinned_sha256",
                             "errorCode": "cli_incompatible_flags", "path": "secret-path"},
                "zcode": {"pinVerified": False, "version": "1.0.0", "errorCode": "pin_mismatch"},
                "kimiwork": {"pinVerified": True},
            },
        }
        value = ops_engine.sanitize_cli_health(raw)
        self.assertEqual(ops_engine.sanitize_cli_health(value), value)
        self.assertEqual(value["verifiedCount"], 2)
        roles = value["roles"]
        self.assertNotIn("kimiwork", roles)
        self.assertEqual(roles["codex"]["availability"], "trusted_on_demand")
        self.assertFalse(roles["codex"]["pinVerified"])
        self.assertEqual(roles["kimicode"]["trustMode"], "pinned_sha256")
        self.assertEqual(roles["kimicode"]["availability"], "pin_verified_on_demand")
        self.assertEqual(roles["antigravity"]["status"], "unavailable")
        self.assertIsNone(roles["antigravity"]["trustMode"])
        self.assertEqual(roles["dsh"]["status"], "needs_review")
        self.assertEqual(roles["dsh"]["pinnedVersion"], "2.3.3")
        self.assertEqual(roles["dsh"]["version"], "2.3.4")
        self.assertEqual(roles["opencode"]["status"], "unavailable")
        self.assertEqual(roles["opencode"]["errorCode"], "cli_incompatible_flags")
        self.assertNotIn("secret-path", json.dumps(value))
        self.assertEqual(roles["zcode"]["pinnedVersion"], "1.0.0")
        self.assertEqual(roles["zcode"]["version"], "")

        for extra in ({"trustMode": "unknown"}, {"status": "unknown"}, {"errorCode": "raw-secret"},
                      {"trustMode": "pinned_sha256"}, {"status": "needs_review", "errorCode": "repin_required"}):
            with self.subTest(extra=extra):
                candidate = {**raw["roles"]["codex"], **extra}
                sanitized = ops_engine.sanitize_cli_health({**raw, "roles": {"codex": candidate}})
                self.assertEqual(sanitized["verifiedCount"], 0)
                self.assertIsNone(sanitized["roles"]["codex"]["trustMode"])
                self.assertNotIn("raw-secret", json.dumps(sanitized))

    def test_probe_local_ops_state_verifies_scm_and_cli_health_honestly(self):
        import time as _time
        with tempfile.TemporaryDirectory() as tmp:
            pub = Path(tmp) / "public"
            (pub / "plugins" / "antigravity" / "teamupagr9pilot").mkdir(parents=True)
            (pub / "plugins" / "antigravity" / "teamupagr9pilot" / "plugin.json").write_text("{}", encoding="utf-8")
            (pub / "plugins" / "kimicode").mkdir(parents=True)
            (pub / "plugins" / "kimicode" / "kimi.plugin.json").write_text("{}", encoding="utf-8")
            (pub / "plugins" / "kimiwork").mkdir(parents=True)
            (pub / "plugins" / "kimiwork" / "kimi.plugin.json").write_text("{}", encoding="utf-8")
            (pub / "dsh-shared-config.json").write_text("{}", encoding="utf-8")
            (pub / "opencode-config.json").write_text("{}", encoding="utf-8")
            (pub / "coordinator-client.json").write_text("{}", encoding="utf-8")

            health = Path(tmp) / "cli-health.json"
            health.write_text(json.dumps({
                "schema": "teamup.cli_health.v1",
                "deploymentId": "DEP-SIX-PROD-62b3fb19",
                "checkedAt": _time.time(),
                "roles": {
                    r: {"pinVerified": True, "online": True}
                    for r in ("antigravity", "kimicode", "dsh", "opencode", "codex")
                },
            }), encoding="utf-8")

            probed_ok = ops_engine.probe_local_ops_state(
                pub,
                deployment_id="DEP-SIX-PROD-62b3fb19",
                cli_health_path=health,
                service_querier=lambda _name: "Running",
            )
            self.assertTrue(probed_ok["services_verified"])
            self.assertTrue(probed_ok["services_ok"])
            self.assertTrue(probed_ok["hosts_verified"])
            self.assertFalse(probed_ok["locks_verified"])
            card_ok = ops_engine.build_ops_status_card(
                deployment_id="DEP-SIX-PROD-62b3fb19",
                ledger_id="LEDGER-1",
                services_ok=probed_ok["services_ok"],
                host_summary=probed_ok["host_configs"],
                services_verified=probed_ok["services_verified"],
                hosts_verified=probed_ok["hosts_verified"],
                locks_verified=probed_ok["locks_verified"],
            )
            self.assertEqual(card_ok["overallStatus"], "healthy")
            self.assertFalse(card_ok["locksVerified"])

            health_data = json.loads(health.read_bytes())
            health_data["roles"].update({
                "codex": {"status": "ready", "trustMode": "authenticode_publisher", "pinVerified": False},
                "dsh": {"status": "needs_review", "pinVerified": False, "errorCode": "repin_required"},
                "kimicode": {"status": "unavailable", "pinVerified": False, "errorCode": "cli_incompatible_flags"},
            })
            health.write_text(json.dumps(health_data), encoding="utf-8")
            probed_trust = ops_engine.probe_local_ops_state(
                pub, deployment_id="DEP-SIX-PROD-62b3fb19", cli_health_path=health,
                service_querier=lambda _name: "Running",
            )
            self.assertFalse(probed_trust["host_configs"]["codex"].get("needs_attention", False))
            self.assertIn("待确认信任", probed_trust["host_configs"]["dsh"]["reason"])
            self.assertIn("所需参数", probed_trust["host_configs"]["kimicode"]["reason"])

            probed_down = ops_engine.probe_local_ops_state(
                pub,
                deployment_id="DEP-SIX-PROD-62b3fb19",
                cli_health_path=health,
                service_querier=lambda name: "Stopped" if name == "TeamUpSigner" else "Running",
            )
            self.assertFalse(probed_down["services_ok"])
            self.assertTrue(probed_down["host_configs"]["codex"]["needs_attention"])
            card_down = ops_engine.build_ops_status_card(
                deployment_id="DEP-SIX-PROD-62b3fb19",
                ledger_id="LEDGER-1",
                services_ok=probed_down["services_ok"],
                host_summary=probed_down["host_configs"],
                services_verified=probed_down["services_verified"],
                hosts_verified=probed_down["hosts_verified"],
                locks_verified=probed_down["locks_verified"],
            )
            self.assertEqual(card_down["hosts"]["codex"]["status"], "needs_attention")

            health_data["roles"]["codex"] = {
                "status": "unavailable", "pinVerified": False, "errorCode": "sandbox_unhealthy",
            }
            health.write_text(json.dumps(health_data), encoding="utf-8")
            probed_sandbox = ops_engine.probe_local_ops_state(
                pub,
                deployment_id="DEP-SIX-PROD-62b3fb19",
                cli_health_path=health,
                service_querier=lambda _name: "Running",
            )
            hosts = probed_sandbox["host_configs"]
            for host_summary in (hosts, ops_engine.host_self_check(hosts)):
                card_sandbox = ops_engine.build_ops_status_card(
                    deployment_id="DEP-SIX-PROD-62b3fb19",
                    ledger_id="LEDGER-1",
                    services_ok=True,
                    host_summary=host_summary,
                )
                codex_check = card_sandbox["hosts"]["codex"]
                self.assertEqual(codex_check["status"], "needs_attention")
                self.assertIn("MXC can start PowerShell", codex_check["suggestedAction"])

            # Missing CLI health probe cannot claim hostsVerified=True
            probed_no_cli = ops_engine.probe_local_ops_state(
                pub,
                deployment_id="DEP-SIX-PROD-62b3fb19",
                cli_health_path=Path(tmp) / "missing-health.json",
                service_querier=lambda _name: "Running",
            )
            self.assertFalse(probed_no_cli["hosts_verified"])

            # Z-Code is included in host_configs when zcode-profile or cli_health.zcode is enrolled
            zprof = Path(tmp) / "zcode-profile"
            cfg = zprof / ".zcode" / "v2" / "provider_config.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(json.dumps({"config": {
                "defaultModelSelection": {"providerId": "go-chat", "modelId": "glm-5.3-flash"},
                "providerConfigRules": {"providerRules": [{"providerId": "go-chat", "config": {
                    "api": {"baseUrl": "https://opencode.ai/zen/go/v1"},
                    "personalModelIds": ["glm-5.3-flash"],
                }}]},
            }}), encoding="utf-8")
            (zprof / "host-credentials-status.json").write_text(
                json.dumps({"role": "zcode", "configured": True, "verified": True, "modelId": "glm-5.3-flash",
                            "providerId": "go-chat", "baseUrl": "https://opencode.ai/zen/go/v1"}),
                encoding="utf-8",
            )
            probed_z_unverified = ops_engine.probe_local_ops_state(
                pub,
                deployment_id="DEP-SIX-PROD-62b3fb19",
                cli_health_path=health,
                service_querier=lambda _name: "Running",
            )
            self.assertIn("zcode", probed_z_unverified["host_configs"])
            self.assertTrue(probed_z_unverified["host_configs"]["zcode"]["unverified"])

            health_with_z = Path(tmp) / "cli-health-z.json"
            health_with_z.write_text(json.dumps({
                "schema": "teamup.cli_health.v1",
                "deploymentId": "DEP-SIX-PROD-62b3fb19",
                "checkedAt": _time.time(),
                "roles": {
                    r: {"pinVerified": True, "online": True}
                    for r in ("antigravity", "kimicode", "dsh", "opencode", "codex", "zcode")
                },
            }), encoding="utf-8")
            probed_z = ops_engine.probe_local_ops_state(
                pub,
                deployment_id="DEP-SIX-PROD-62b3fb19",
                cli_health_path=health_with_z,
                service_querier=lambda _name: "Running",
            )
            self.assertTrue(probed_z["host_configs"]["zcode"]["present"])
            self.assertFalse(probed_z["host_configs"]["zcode"].get("needs_attention", False))
            self.assertIn("glm-5.3-flash", probed_z["host_configs"]["zcode"]["reason"])
            cfg.unlink()
            stale_receipt = ops_engine.probe_local_ops_state(
                pub, deployment_id="DEP-SIX-PROD-62b3fb19", cli_health_path=health_with_z,
                service_querier=lambda _name: "Running",
            )
            self.assertTrue(stale_receipt["host_configs"]["zcode"]["needs_attention"])


if __name__ == "__main__":
    unittest.main()
