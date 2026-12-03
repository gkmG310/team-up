"""Test the compiled setup, pinned resources and read-only entry points on Windows."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
OPS = "TeamUpOps.ps1"
LAUNCHER = "Start-SixHostSharedPilot.ps1"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


@unittest.skipUnless(os.name == "nt", "Windows PowerShell and .NET Framework compiler required")
class InstallerBuildTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.env = dict(os.environ, PSModulePath=str(self.tmp / "missing-modules"))

    def build(self, repo: Path) -> Path:
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        out_dir = self.tmp / "build with spaces"
        build = subprocess.run(
            [
                str(powershell),
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "RemoteSigned",
                "-File",
                str(repo / "scripts" / "build_installer.ps1"),
                "-OutDir",
                str(out_dir),
            ],
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(build.returncode, 0, build.stderr + build.stdout)
        exe = out_dir / "TeamUpSetup.exe"
        raw = exe.read_bytes()
        self.assertTrue(raw.startswith(b"MZ"))
        self.assertEqual(
            (out_dir / "TeamUpSetup.sha256").read_text(encoding="ascii").strip(),
            f"{sha256(raw)} *TeamUpSetup.exe",
        )
        self.assertIn((repo / "scripts" / OPS).read_bytes(), raw)
        self.assertIn((repo / "scripts" / LAUNCHER).read_bytes(), raw)
        return exe

    def invoke(self, exe: Path, *args: str, ok: bool = True) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [str(exe), *args],
            cwd=self.tmp,
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        return result

    def test_real_build_checks_embedded_payload_without_installing(self):
        manifest = (REPO / "installer" / "TeamUpSetup.manifest").read_text(encoding="utf-8")
        self.assertIn('<requestedExecutionLevel level="asInvoker" uiAccess="false"', manifest)
        exe = self.build(REPO)
        ops = REPO / "scripts" / OPS
        ops_sha = sha256(ops.read_bytes())
        launcher_sha = sha256((REPO / "scripts" / LAUNCHER).read_bytes())
        result = self.invoke(exe, "--validate-only", "--expected-sha256", ops_sha.lower())
        self.assertEqual(json.loads(result.stdout), {
            "ok": True,
            "mode": "validate-only",
            "scope": "embedded-payload",
            "opsEmbedded": True,
            "launcherEmbedded": True,
            "fullInstallerEmbedded": False,
            "installPerformed": False,
            "adminRequiredForAction": False,
            "opsSha256": ops_sha,
            "launcherSha256": launcher_sha,
        })
        self.invoke(exe, "--validate-only", "--ops-script", str(ops))
        self.invoke(exe, "--validate-only", "--expected-sha256", "0" * 64, ok=False)

        different = self.tmp / OPS
        different.write_bytes(ops.read_bytes() + b"# drift\n")
        self.invoke(exe, "--validate-only", "--ops-script", str(different), ok=False)
        self.invoke(exe, "--validate-only", "--ops-script", str(self.tmp / "missing.ps1"), ok=False)
        self.invoke(exe, "--validate-only", "--install", ok=False)
        self.invoke(exe, "--validate-only", "--bundle", str(self.tmp), ok=False)
        self.invoke(exe, "--validate-only", "--status", "--install", ok=False)

    def build_fixture(self, runtime: bytes) -> tuple[Path, bytes]:
        repo = self.tmp / "fixture repo"
        (repo / "scripts").mkdir(parents=True)
        shutil.copytree(REPO / "installer", repo / "installer")
        shutil.copyfile(REPO / "scripts" / "build_installer.ps1", repo / "scripts" / "build_installer.ps1")
        (repo / "scripts" / OPS).write_text(
            """
param([string]$Action, [string]$ActiveTag, [switch]$Json, [switch]$ElevatedAttempt)
@{fixture='embedded ops'; action=$Action; tag=$ActiveTag; json=[bool]$Json;
  elevated=[bool]$ElevatedAttempt; modulePath=$env:PSModulePath} | ConvertTo-Json -Compress
""",
            encoding="utf-8",
        )
        launcher = """
param(
    [string]$Tag, [string]$Bundle, [string]$ManifestSha256, [string]$RuntimeArchive,
    [switch]$ValidateOnly, [switch]$InstallProduction
)
if (!$ValidateOnly -or !$InstallProduction) { throw 'Unexpected fixture invocation' }
if ((Get-FileHash -LiteralPath $RuntimeArchive).Hash -cne 'RUNTIME_SHA256') { throw 'Runtime pin mismatch' }
$manifest = [IO.Path]::Combine($Bundle, 'manifest.json')
if ((Get-FileHash -LiteralPath $manifest).Hash -ine $ManifestSha256) { throw 'Manifest pin mismatch' }
$pins = Get-Content -Raw -LiteralPath $manifest | ConvertFrom-Json
if ($Tag -cne $pins.tag) { throw 'Tag pin mismatch' }
foreach ($pin in $pins.files.PSObject.Properties) {
    $source = [IO.Path]::Combine($Bundle, $pin.Name)
    if ((Get-FileHash -LiteralPath $source).Hash -ine $pin.Value) { throw 'Bundle pin mismatch' }
}
'fixture preflight ran'
""".replace("RUNTIME_SHA256", sha256(runtime)).encode("utf-8")
        (repo / "scripts" / LAUNCHER).write_bytes(launcher)
        return self.build(repo), launcher

    def test_non_admin_dispatch_and_install_preflight(self):
        runtime = b"fixture runtime"
        exe, launcher = self.build_fixture(runtime)
        loose_ops = exe.parent / OPS
        loose_ops.write_text("throw 'unexpected loose script execution'\n", encoding="utf-8")
        for action in ("Status", "Start", "Stop"):
            with self.subTest(action=action):
                result = self.invoke(exe, f"--{action.lower()}", "--active-tag", "deadbeef")
                card = json.loads(result.stdout)
                self.assertEqual(card["fixture"], "embedded ops")
                self.assertEqual(card["action"], action)
                self.assertEqual(card["tag"], "deadbeef")
                self.assertEqual(card["json"], action == "Status")
                self.assertFalse(card["elevated"])
                self.assertNotIn(self.env["PSModulePath"], card["modulePath"])

        bundle = self.tmp / "bundle O'Brien 測試"
        bundle.mkdir()
        runtime_archive = self.tmp / "runtime O'Brien 測試.zip"
        runtime_archive.write_bytes(runtime)
        files = {
            LAUNCHER: launcher,
            "candidate.zip": b"fixture candidate",
            "LabLauncher.R9.dll": b"fixture DLL",
            "project.bundle": b"fixture project bundle",
        }
        for filename, data in files.items():
            (bundle / filename).write_bytes(data)
        manifest = {
            "tag": "aabbccdd",
            "production": True,
            "files": {name: sha256(data) for name, data in files.items()},
        }
        raw_manifest = json.dumps(manifest).encode("utf-8")
        manifest_path = bundle / "manifest.json"
        manifest_path.write_bytes(raw_manifest)
        install_args = (
            "--install", "--bundle", str(bundle), "--runtime-archive", str(runtime_archive),
            "--manifest-sha256", sha256(raw_manifest), "--launcher-sha256", sha256(launcher),
        )

        success = json.loads(self.invoke(exe, "--validate-only", *install_args).stdout)
        self.assertEqual(success["scope"], "install-inputs")
        self.assertFalse(success["installPerformed"])
        self.assertTrue(success["adminRequiredForAction"])
        self.invoke(exe, "--validate-only", *install_args[:-2], ok=False)
        self.invoke(exe, "--validate-only", *install_args, "--tag", "ffffffff", ok=False)

        replacement = b"throw 'unexpected external launcher'\n"
        (bundle / LAUNCHER).write_bytes(replacement)
        self.invoke(exe, "--validate-only", *install_args, ok=False)
        self.invoke(exe, "--validate-only", *install_args[:-1], sha256(replacement), ok=False)
        (bundle / LAUNCHER).write_bytes(launcher)

        for path, original in [
            (runtime_archive, runtime),
            (manifest_path, raw_manifest),
            (bundle / "candidate.zip", files["candidate.zip"]),
            (bundle / "project.bundle", files["project.bundle"]),
        ]:
            with self.subTest(path=path.name):
                path.write_bytes(original + b" drift")
                self.invoke(exe, "--validate-only", *install_args, ok=False)
                path.write_bytes(original)

        gui_validate = json.loads(self.invoke(exe, "--gui", "--validate-only").stdout)
        self.assertEqual(gui_validate["scope"], "gui-wizard")
        self.assertFalse(gui_validate["installPerformed"])
        self.assertTrue(gui_validate["opsEmbedded"])
        self.assertTrue(gui_validate["launcherEmbedded"])

        # Security gates must run BEFORE --gui
        self.invoke(exe, "--gui", "--upgrade", ok=False)
        self.invoke(exe, "--gui", "--validate-only", "--expected-sha256", "0" * 64, ok=False)

        manifest_xml = (REPO / "installer" / "TeamUpSetup.manifest").read_text(encoding="utf-8")
        self.assertIn("PerMonitorV2", manifest_xml)


if __name__ == "__main__":
    unittest.main()
