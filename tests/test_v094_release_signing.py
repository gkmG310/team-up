"""Pure-stdlib tests for v0.94 release checksums, Ed25519 signing, and workflow hardening."""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "release_integrity.py"
ALLOWED_SIGNERS = REPO_ROOT / "packaging" / "allowed_signers"
RELEASE_YML = REPO_ROOT / ".github" / "workflows" / "release-desktop.yml"
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_SECURITY_DOC = REPO_ROOT / "docs" / "RELEASE-SECURITY.md"
SECURITY_MD = REPO_ROOT / "SECURITY.md"
CONTRIBUTING_MD = REPO_ROOT / "CONTRIBUTING.md"


def _load_module():
    spec = importlib.util.spec_from_file_location("release_integrity", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mod = _load_module()


def _create_sample_artifacts(directory: Path) -> dict[str, bytes]:
    samples = {
        "team-up_0.9.4_x64-setup.exe": b"MZ-fake-windows-exe-payload\n",
        "team-up_0.9.4_x64.msi": b"MSI-fake-windows-msi-payload\n",
        "Team-Up_0.9.4_aarch64.dmg": b"DMG-fake-macos-dmg-payload\n",
        "Team-Up_0.9.4_aarch64.app.tar.gz": b"TGZ-fake-macos-app-payload\n",
        "team_up-0.9.4-py3-none-any.whl": b"PK-fake-wheel-payload\n",
        "team_up-0.9.4.tar.gz": b"TAR-fake-sdist-payload\n",
    }
    for name, data in samples.items():
        (directory / name).write_bytes(data)
    # Files that MUST be excluded from SHA256SUMS.txt
    (directory / "team_up-0.9.4-src.tar.gz").write_bytes(b"excluded-src-archive\n")
    (directory / "SHA256SUMS.txt").write_bytes(b"stale-checksums\n")
    (directory / "SHA256SUMS.txt.sig").write_bytes(b"stale-sig\n")
    (directory / "README.txt").write_bytes(b"not-a-release-artifact\n")
    return samples


class TestV094ReleaseSigning(unittest.TestCase):
    def test_checksums_generation_filters_sorts_and_enforces_pure_lf(self) -> None:
        with tempfile.TemporaryDirectory(prefix="teamup-v094-cs-") as tmp:
            root = Path(tmp)
            samples = _create_sample_artifacts(root)
            out_file = root / "SHA256SUMS.txt"

            rc = mod.main(["checksums", "--dir", str(root), "--out", str(out_file)])
            self.assertEqual(rc, 0)

            raw = out_file.read_bytes()
            self.assertNotIn(b"\r", raw, "SHA256SUMS.txt must use pure LF")
            lines = raw.decode("utf-8").splitlines()
            expected_names = sorted(samples.keys())
            self.assertEqual(len(lines), len(expected_names))

            for line, name in zip(lines, expected_names):
                expected_hash = hashlib.sha256(samples[name]).hexdigest()
                self.assertEqual(line, f"{expected_hash}  {name}")

    def test_checksums_fails_when_zero_artifacts_found(self) -> None:
        with tempfile.TemporaryDirectory(prefix="teamup-v094-empty-") as tmp:
            root = Path(tmp)
            (root / "team_up-0.9.4-src.tar.gz").write_bytes(b"excluded\n")
            (root / "notes.txt").write_bytes(b"ignored\n")
            out_file = root / "SHA256SUMS.txt"

            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc = mod.main(["checksums", "--dir", str(root), "--out", str(out_file)])
            self.assertNotEqual(rc, 0)
            self.assertFalse(out_file.exists())

    def test_sign_and_verify_happy_path_and_tamper_rejections(self) -> None:
        with tempfile.TemporaryDirectory(prefix="teamup-v094-sign-") as tmp:
            base = Path(tmp)
            key_dir = base / "keys-a"
            wrong_key_dir = base / "keys-b"
            assets_dir = base / "assets"
            assets_dir.mkdir()

            priv_a, _pub_a, allowed_a = mod.generate_keypair(key_dir)
            _priv_b, _pub_b, allowed_b = mod.generate_keypair(wrong_key_dir)

            signers_a = base / "allowed_signers_a"
            signers_a.write_bytes((allowed_a + "\n").encode("utf-8"))
            signers_b = base / "allowed_signers_b"
            signers_b.write_bytes((allowed_b + "\n").encode("utf-8"))

            _create_sample_artifacts(assets_dir)
            checksums = assets_dir / "SHA256SUMS.txt"
            stale_sig = assets_dir / "SHA256SUMS.txt.sig"
            mod.generate_checksums(assets_dir, checksums)

            # Corrupt/stale .sig present must fail even when require_signature=False
            with self.assertRaises(ValueError):
                mod.verify_release(assets_dir, checksums, signers_a, require_signature=False)

            stale_sig.unlink()

            # Verify fails when signature is required but missing
            with self.assertRaises(ValueError):
                mod.verify_release(assets_dir, checksums, signers_a, require_signature=True)

            # Verify succeeds without signature when .sig is absent and not required
            verified_unsigned = mod.verify_release(assets_dir, checksums, signers_a, require_signature=False)
            self.assertEqual(len(verified_unsigned), 6)

            # Sign with explicit --key file
            sig_path = mod.sign_file(checksums, priv_a)
            self.assertTrue(sig_path.is_file())
            self.assertNotIn(b"\r", sig_path.read_bytes())

            # Happy path verify with --require-signature via CLI
            rc = mod.main([
                "verify",
                "--dir",
                str(assets_dir),
                "--checksums",
                str(checksums),
                "--allowed-signers",
                str(signers_a),
                "--require-signature",
            ])
            self.assertEqual(rc, 0)

            # Sign via raw TEAMUP_RELEASE_SIGNING_KEY environment variable
            sig_path.unlink()
            raw_priv = priv_a.read_text(encoding="utf-8")
            sig_from_env = mod.sign_file(
                checksums,
                None,
                env={"TEAMUP_RELEASE_SIGNING_KEY": raw_priv.replace("\n", "\r\n")},
            )
            self.assertTrue(sig_from_env.is_file())
            mod.verify_release(assets_dir, checksums, signers_a, require_signature=True)

            # Wrong public key rejection
            with self.assertRaises(ValueError):
                mod.verify_release(assets_dir, checksums, signers_b, require_signature=True)

            # Tampered SHA256SUMS.txt rejection (even 1 extra byte breaks signature)
            original_manifest = checksums.read_bytes()
            checksums.write_bytes(original_manifest + b"\n")
            with self.assertRaises(ValueError):
                mod.verify_release(assets_dir, checksums, signers_a, require_signature=True)
            checksums.write_bytes(original_manifest)

            # Tampered binary rejection
            exe_path = assets_dir / "team-up_0.9.4_x64-setup.exe"
            original_exe = exe_path.read_bytes()
            exe_path.write_bytes(original_exe + b"X")
            with self.assertRaises(ValueError):
                mod.verify_release(assets_dir, checksums, signers_a, require_signature=True)
            exe_path.write_bytes(original_exe)

            # Re-verify passes after restoration
            self.assertEqual(len(mod.verify_release(assets_dir, checksums, signers_a, require_signature=True)), 6)

            # Failed sign_file must preserve pre-existing valid .sig byte-for-byte
            good_sig_bytes = sig_from_env.read_bytes()
            with self.assertRaises(RuntimeError):
                mod.sign_file(
                    checksums,
                    None,
                    env={"TEAMUP_RELEASE_SIGNING_KEY": "not-a-valid-openssh-key"},
                )
            self.assertTrue(sig_from_env.is_file())
            self.assertEqual(sig_from_env.read_bytes(), good_sig_bytes)
            self.assertEqual(len(mod.verify_release(assets_dir, checksums, signers_a, require_signature=True)), 6)

    def test_verify_rejects_path_traversal_whitespace_and_case_duplicates(self) -> None:
        with tempfile.TemporaryDirectory(prefix="teamup-v094-trav-") as tmp:
            base = Path(tmp)
            outside = base / "outside.exe"
            outside.write_bytes(b"outside-secret")
            assets = base / "assets"
            assets.mkdir()
            digest = hashlib.sha256(b"outside-secret").hexdigest()
            checksums = assets / "SHA256SUMS.txt"
            checksums.write_bytes(f"{digest}  ../outside.exe\n".encode("utf-8"))

            with self.assertRaises(ValueError):
                mod.verify_release(assets, checksums)

            # Leading/trailing whitespace rejected (Win32 strips trailing spaces)
            real_exe = assets / "Team.Up_0.9.4_x64-setup.exe"
            real_exe.write_bytes(b"real-exe")
            real_digest = hashlib.sha256(b"real-exe").hexdigest()
            for bad_name in ("Team.Up_0.9.4_x64-setup.exe ", " Team.Up_0.9.4_x64-setup.exe"):
                checksums.write_bytes(f"{real_digest}  {bad_name}\n".encode("utf-8"))
                with self.assertRaises(ValueError):
                    mod.verify_release(assets, checksums)

            # Case-insensitive duplicate rejected when os.path.normcase folds case
            dup_manifest = (
                f"{real_digest}  Team.Up_0.9.4_x64-setup.exe\n"
                f"{real_digest}  TEAM.UP_0.9.4_X64-SETUP.EXE\n"
            ).encode("utf-8")
            checksums.write_bytes(dup_manifest)
            with mock.patch.object(os.path, "normcase", side_effect=str.lower):
                with self.assertRaises(ValueError):
                    mod.verify_release(assets, checksums)

            # Relative --checksums resolves inside artifact_dir before CWD
            other_dir = base / "other"
            other_dir.mkdir()
            (other_dir / "SHA256SUMS.txt").write_bytes(b"corrupt-cwd-manifest\n")
            checksums.write_bytes(f"{real_digest}  Team.Up_0.9.4_x64-setup.exe\n".encode("utf-8"))
            prev_cwd = os.getcwd()
            try:
                os.chdir(other_dir)
                verified = mod.verify_release(assets, Path("SHA256SUMS.txt"))
                self.assertEqual(verified, ["Team.Up_0.9.4_x64-setup.exe"])
            finally:
                os.chdir(prev_cwd)

    def test_checksums_skips_symlinks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="teamup-v094-sym-") as tmp:
            base = Path(tmp)
            assets = base / "assets"
            assets.mkdir()
            real_exe = assets / "Team.Up_0.9.4_x64-setup.exe"
            real_exe.write_bytes(b"real-exe")
            target = base / "outside.exe"
            target.write_bytes(b"outside-exe")
            link_path = assets / "linked.exe"

            created_real_symlink = False
            try:
                link_path.symlink_to(target)
                created_real_symlink = True
            except OSError:
                # Non-privileged Windows without Developer Mode: create a regular file and patch is_symlink
                link_path.write_bytes(b"simulated-symlink")

            out_file = assets / "SHA256SUMS.txt"
            if created_real_symlink:
                rows = mod.generate_checksums(assets, out_file)
            else:
                orig_is_symlink = Path.is_symlink

                def _fake_is_symlink(self_path: Path) -> bool:
                    return self_path.name == "linked.exe" or orig_is_symlink(self_path)

                with mock.patch.object(Path, "is_symlink", _fake_is_symlink):
                    rows = mod.generate_checksums(assets, out_file)
            self.assertEqual([name for _digest, name in rows], ["Team.Up_0.9.4_x64-setup.exe"])

    def test_keygen_refuses_git_repo_and_worktree_dirs(self) -> None:
        # Must refuse inside actual repository
        with self.assertRaises(ValueError):
            mod.generate_keypair(REPO_ROOT / "packaging" / "bad-keys")

        # Must refuse inside a directory containing a .git directory or .git worktree file
        with tempfile.TemporaryDirectory(prefix="teamup-v094-gitguard-") as tmp:
            base = Path(tmp)
            repo_dir = base / "fake-repo"
            (repo_dir / ".git").mkdir(parents=True)
            with self.assertRaises(ValueError):
                mod.generate_keypair(repo_dir / "nested" / "keys")

            wt_dir = base / "fake-worktree"
            wt_dir.mkdir()
            (wt_dir / ".git").write_text("gitdir: /some/path\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                mod.generate_keypair(wt_dir / "keys")

    def test_allowed_signers_format_and_no_private_key_in_repo(self) -> None:
        self.assertTrue(ALLOWED_SIGNERS.is_file(), "packaging/allowed_signers must exist")
        raw = ALLOWED_SIGNERS.read_bytes()
        self.assertNotIn(b"\r", raw, "packaging/allowed_signers must use pure LF")
        lines = [line for line in raw.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, "packaging/allowed_signers should contain the release public key line")
        self.assertRegex(
            lines[0],
            r"^release@team-up ssh-ed25519 [A-Za-z0-9+/=]{40,}$",
            "packaging/allowed_signers must match 'release@team-up ssh-ed25519 <base64>'",
        )
        self.assertNotIn("PRIVATE KEY", raw.decode("utf-8"))
        # Ensure no private key file exists under packaging/
        private_header = b"-----BEGIN OPENSSH " b"PRIVATE KEY-----"
        for path in (REPO_ROOT / "packaging").rglob("*"):
            if path.is_file():
                self.assertNotIn(private_header, path.read_bytes())

    def test_release_workflow_yaml_and_security_gates(self) -> None:
        text = RELEASE_YML.read_text(encoding="utf-8")
        self.assertNotIn(b"\r", RELEASE_YML.read_bytes(), "release-desktop.yml must use pure LF")

        try:
            import yaml  # type: ignore
        except ModuleNotFoundError:
            yaml = None
        if yaml is not None:
            parsed = yaml.safe_load(text)
            self.assertIsInstance(parsed, dict)
            self.assertIn("jobs", parsed)
            self.assertIn("build-tauri-desktop", parsed["jobs"])
            self.assertIn("publish-python-assets", parsed["jobs"])
            pub_perms = parsed["jobs"]["publish-python-assets"].get("permissions", {})
            self.assertEqual(pub_perms.get("contents"), "write")
            self.assertEqual(pub_perms.get("id-token"), "write")
            self.assertEqual(pub_perms.get("attestations"), "write")

        for required in (
            "prepare_desktop_bundle.py --build-sidecar",
            "prepare_desktop_bundle.py --verify-only --require-real-sidecar",
            "APPLE_CERTIFICATE:",
            "APPLE_CERTIFICATE_PASSWORD:",
            "APPLE_SIGNING_IDENTITY:",
            "APPLE_ID:",
            "APPLE_PASSWORD:",
            "APPLE_TEAM_ID:",
            "TAURI_SIGNING_PRIVATE_KEY:",
            "TAURI_SIGNING_PRIVATE_KEY_PASSWORD:",
            "WINDOWS_CERTIFICATE:",
            "WINDOWS_CERTIFICATE_PASSWORD:",
            "TEAMUP_RELEASE_SIGNING_KEY",
            "scripts/release_integrity.py checksums",
            "scripts/release_integrity.py sign",
            "scripts/release_integrity.py verify",
            "packaging/allowed_signers",
            "--require-signature",
            "SHA256SUMS.txt.sig",
            "--clobber",
            "rm -f release-assets/*-src.tar.gz",
            "actions/attest-build-provenance@v2",
            "id-token: write",
            "attestations: write",
        ):
            self.assertIn(required, text, f"Missing expected release workflow clause: {required}")

        # Verification gate must run after --build-sidecar and before tauri-action
        idx_build = text.index("prepare_desktop_bundle.py --build-sidecar")
        idx_verify = text.index("prepare_desktop_bundle.py --verify-only --require-real-sidecar")
        idx_tauri = text.index("tauri-apps/tauri-action@v0")
        self.assertLess(idx_build, idx_verify)
        self.assertLess(idx_verify, idx_tauri)

    def test_ci_workflow_and_docs_solidification(self) -> None:
        ci_text = CI_YML.read_text(encoding="utf-8")
        self.assertIn("'test_v094_*.py'", ci_text)

        for path in (
            SCRIPT_PATH,
            ALLOWED_SIGNERS,
            RELEASE_YML,
            CI_YML,
            RELEASE_SECURITY_DOC,
            SECURITY_MD,
            CONTRIBUTING_MD,
            Path(__file__),
        ):
            self.assertTrue(path.is_file(), f"Missing file: {path}")
            self.assertNotIn(b"\r", path.read_bytes(), f"CR byte found in {path}")

        doc_text = RELEASE_SECURITY_DOC.read_text(encoding="utf-8")
        for token in (
            "SHA256SUMS.txt",
            "SHA256SUMS.txt.sig",
            "gh attestation verify",
            "INTEGRITY.json",
            "TEAMUP_ALLOW_UNVERIFIED_ENGINE=1",
            "--verify-only --require-real-sidecar",
            "TEAMUP_RELEASE_SIGNING_KEY",
            "packaging/allowed_signers",
            'cmd /c "ssh-keygen -Y verify',
            "Team.Up_*.exe",
        ):
            self.assertIn(token, doc_text, f"Missing expected doc token: {token}")
        self.assertNotIn("Get-Content SHA256SUMS.txt -Raw | ssh-keygen", doc_text)
        self.assertNotIn("Team-Up_*.exe", doc_text)

        sec_text = SECURITY_MD.read_text(encoding="utf-8")
        self.assertIn("docs/RELEASE-SECURITY.md", sec_text)
        self.assertIn("packaging/allowed_signers", sec_text)

        contrib_text = CONTRIBUTING_MD.read_text(encoding="utf-8")
        self.assertIn("docs/RELEASE-SECURITY.md", contrib_text)

        # Ensure docs obey wording policy (no banned terms)
        for path in (RELEASE_SECURITY_DOC, SECURITY_MD, CONTRIBUTING_MD):
            lower = path.read_text(encoding="utf-8").lower()
            for banned in ("claude", "open source", "100% rust"):
                self.assertNotIn(banned, lower, f"Banned phrase {banned!r} found in {path.name}")


if __name__ == "__main__":
    unittest.main()
