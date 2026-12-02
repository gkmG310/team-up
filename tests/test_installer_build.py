"""Phase 3 P1 tests: native TeamUpSetup.exe UAC manifest, PE binary compile, and --validate-only."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest


class InstallerBuildTests(unittest.TestCase):
    def test_manifest_build_and_validate_only(self):
        repo = Path(__file__).resolve().parents[1]
        manifest = repo / "installer" / "TeamUpSetup.manifest"
        self.assertTrue(manifest.is_file())
        manifest_text = manifest.read_text(encoding="utf-8")
        self.assertIn("<requestedExecutionLevel", manifest_text)
        self.assertIn('uiAccess="false"', manifest_text)
        cs_text = (repo / "installer" / "TeamUpSetup.cs").read_text(encoding="utf-8")
        self.assertIn("WindowsBuiltInRole.Administrator", cs_text)
        self.assertIn('Verb = "runas"', cs_text)

        build_ps1 = repo / "scripts" / "build_installer.ps1"
        self.assertTrue(build_ps1.is_file())

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "dist"
            build = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(build_ps1),
                    "-OutDir",
                    str(out_dir),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(build.returncode, 0, build.stderr + build.stdout)
            exe = out_dir / "TeamUpSetup.exe"
            self.assertTrue(exe.is_file())
            raw = exe.read_bytes()
            self.assertTrue(raw.startswith(b"MZ"))
            actual_sha = hashlib.sha256(raw).hexdigest().upper()
            sha_file = (out_dir / "TeamUpSetup.sha256").read_text(encoding="ascii").strip()
            self.assertTrue(sha_file.startswith(actual_sha))

            ops_ps1 = repo / "scripts" / "TeamUpOps.ps1"
            ops_sha = hashlib.sha256(ops_ps1.read_bytes()).hexdigest().upper()
            val = subprocess.run(
                [
                    str(exe),
                    "--validate-only",
                    "--ops-script",
                    str(ops_ps1),
                    "--expected-sha256",
                    ops_sha,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(val.returncode, 0, val.stderr + val.stdout)
            payload = json.loads(val.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["mode"], "validate-only")

            bad = subprocess.run(
                [
                    str(exe),
                    "--validate-only",
                    "--ops-script",
                    str(ops_ps1),
                    "--expected-sha256",
                    "0" * 64,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertNotEqual(bad.returncode, 0)


if __name__ == "__main__":
    unittest.main()
