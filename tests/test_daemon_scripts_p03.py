from __future__ import annotations

from pathlib import Path
import os
import shutil
import subprocess
import unittest


REPO = Path(__file__).resolve().parents[1]
START_SCRIPT = REPO / "scripts" / "start_teamupd.ps1"
STOP_SCRIPT = REPO / "scripts" / "stop_teamupd.ps1"
POWERSHELL = shutil.which("powershell.exe") or shutil.which("powershell")
AST_PARSER = r"""
$Path = $env:P03_SCRIPT_TO_PARSE
$tokens = $null
$errors = $null
[void][System.Management.Automation.Language.Parser]::ParseFile(
    $Path,
    [ref]$tokens,
    [ref]$errors
)
if ($errors.Count -gt 0) {
    foreach ($parseError in $errors) {
        [Console]::Error.WriteLine($parseError.ToString())
    }
    exit 1
}
"""


class TestDaemonScriptsP03(unittest.TestCase):
    def assert_valid_powershell(self, script: Path) -> None:
        if POWERSHELL is None:
            self.skipTest("Windows PowerShell is required for AST validation")
        result = subprocess.run(
            [
                POWERSHELL,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                AST_PARSER,
            ],
            capture_output=True,
            text=True,
            encoding="mbcs",
            errors="replace",
            timeout=30,
            check=False,
            env={**os.environ, "P03_SCRIPT_TO_PARSE": str(script)},
        )
        self.assertEqual(
            result.returncode,
            0,
            f"{script.name} has PowerShell syntax errors:\n{result.stdout}\n{result.stderr}",
        )

    def test_start_script_has_zero_syntax_errors(self) -> None:
        self.assert_valid_powershell(START_SCRIPT)

    def test_stop_script_has_zero_syntax_errors(self) -> None:
        self.assert_valid_powershell(STOP_SCRIPT)

    def test_start_parameters_and_user_startup_registration(self) -> None:
        source = START_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("[string]$DataDir = 'D:\\Teamup\\data'", source)
        self.assertIn("[int]$Port = 8766", source)
        for name in ("OpenBrowser", "InstallStartup", "RemoveStartup"):
            self.assertIn(f"[switch]${name}", source)
        self.assertIn(
            "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run",
            source,
        )
        self.assertIn("$runName = 'TeamUpV030Daemon'", source)
        self.assertIn("New-ItemProperty", source)
        self.assertIn("Remove-ItemProperty", source)

    def test_detached_creation_precedes_hidden_process_fallback(self) -> None:
        source = START_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("Invoke-CimMethod -ClassName Win32_Process -MethodName Create", source)
        self.assertIn("$env:PYTHONPATH", source)
        self.assertIn("-RedirectStandardOutput $outLog", source)
        self.assertIn("-RedirectStandardError $errLog", source)
        self.assertIn("-WindowStyle Hidden", source)
        self.assertLess(
            source.index("Invoke-CimMethod -ClassName Win32_Process"),
            source.index("$proc = Start-Process -FilePath"),
        )

    def test_stop_waits_up_to_five_seconds_for_port_release(self) -> None:
        source = STOP_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("[Diagnostics.Stopwatch]::StartNew()", source)
        self.assertIn("$stopwatch.ElapsedMilliseconds -lt 5000", source)
        self.assertIn("[Math]::Min(250, $remainingMilliseconds)", source)
        self.assertIn("Get-NetTCPConnection", source)
        self.assertIn("127.0.0.1:$Port", source)

    def test_port_owner_identification_requires_teamupd_module(self) -> None:
        for script in (START_SCRIPT, STOP_SCRIPT):
            source = script.read_text(encoding="utf-8")
            self.assertIn("function Test-TeamUpDaemonProcess", source)
            self.assertIn("-m\\s+", source)
            self.assertNotIn("-like '*teamupd*'", source)

    def test_scripts_do_not_use_powershell_7_only_operators(self) -> None:
        source = START_SCRIPT.read_text(encoding="utf-8") + STOP_SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("&&", source)
        self.assertNotIn("??", source)


if __name__ == "__main__":
    unittest.main()
