# Release Security & Verification SOP / 发布签名与完整性核验手册

This document describes how users verify Team Up downloads, how the desktop shell verifies its bundled engine at startup, and the mandatory signing gates maintainers follow for every release.

## 1. User Download Verification / 用户下载核验

Every tagged release publishes three independent integrity proofs alongside the Windows, macOS, and Python artifacts:

1. **`SHA256SUMS.txt`** — Canonical SHA-256 digest list covering all `.exe`, `.msi`, `.dmg`, `.app.tar.gz`, `.whl`, and `.tar.gz` release assets.
2. **`SHA256SUMS.txt.sig`** — OpenSSH Ed25519 signature over `SHA256SUMS.txt` under namespace `teamup-release` and identity `release@team-up`, verifiable against [packaging/allowed_signers](../packaging/allowed_signers).
3. **GitHub SLSA Build Provenance** — Signed provenance attestations bound to the exact GitHub Actions workflow run and commit.

### Quick Verification with `release_integrity.py`

Download the release artifacts, `SHA256SUMS.txt`, and `SHA256SUMS.txt.sig` into one folder (for example `./release-assets`), then run:

```bash
python scripts/release_integrity.py verify \
  --dir ./release-assets \
  --allowed-signers packaging/allowed_signers \
  --require-signature
```

### Manual OpenSSH & Checksum Verification

```bash
# 1. Verify the Ed25519 signature on SHA256SUMS.txt
ssh-keygen -Y verify \
  -f packaging/allowed_signers \
  -I release@team-up \
  -n teamup-release \
  -s SHA256SUMS.txt.sig < SHA256SUMS.txt

# 2. Verify downloaded file hashes (Linux/macOS)
sha256sum -c --ignore-missing SHA256SUMS.txt
```

On Windows PowerShell (use `cmd /c` redirection so PowerShell does not re-encode LF bytes, or use `python scripts/release_integrity.py verify` above):

```powershell
cmd /c "ssh-keygen -Y verify -f packaging\allowed_signers -I release@team-up -n teamup-release -s SHA256SUMS.txt.sig < SHA256SUMS.txt"
Get-FileHash .\Team.Up_*.exe -Algorithm SHA256
```

### GitHub SLSA Attestation Verification

```bash
gh attestation verify ./release-assets/<artifact-file> --repo gkmG310/team-up
```

## 2. Desktop Launch Self-Verification / 桌面端启动自校验

At build time, `scripts/prepare_desktop_bundle.py` generates `INTEGRITY.json` inside `bundled-engine/` and embeds its root SHA-256 hash into the Rust Tauri desktop shell.

- On every launch, the desktop shell verifies `INTEGRITY.json` against the Rust-embedded root hash and checks all bundled engine files before starting the Python sidecar.
- Any missing, added, or modified engine file causes startup to fail closed instead of executing tampered code.
- For local desktop development against live edited Python sources, set `TEAMUP_ALLOW_UNVERIFIED_ENGINE=1` to bypass the embedded hash check explicitly. Never set this flag in production or packaged releases.

## 3. Mandatory Maintainer Release Gate / 维护者发版硬门禁

1. **Key hygiene**: Keep the Ed25519 release signing private key strictly offline outside any Git repository (for example generated via `python scripts/release_integrity.py keygen --out-dir <offline-dir>`). Only the public key line belongs in [packaging/allowed_signers](../packaging/allowed_signers).
2. **Bundle & real sidecar check**: Confirm `python scripts/prepare_desktop_bundle.py --verify-only --require-real-sidecar` passes before packaging.
3. **Complete checksums**: Generate `SHA256SUMS.txt` over the combined Windows, macOS, and Python release assets using `scripts/release_integrity.py checksums`.
4. **Sign & verify**: Sign `SHA256SUMS.txt` into `SHA256SUMS.txt.sig` (`scripts/release_integrity.py sign`) and pass `scripts/release_integrity.py verify --require-signature` against [packaging/allowed_signers](../packaging/allowed_signers).
5. **SLSA attestation**: Confirm the `Attest build provenance (SLSA)` step succeeds in `.github/workflows/release-desktop.yml`.

## 4. Optional Commercial OS Code Signing Secrets / 商业代码签名密钥接入

`.github/workflows/release-desktop.yml` already wires optional commercial signing secrets into `tauri-apps/tauri-action@v0`. Signing activates automatically once the repository secrets are configured:

| Secret | Purpose |
| --- | --- |
| `TEAMUP_RELEASE_SIGNING_KEY` | Raw OpenSSH Ed25519 private key for signing `SHA256SUMS.txt.sig` in CI |
| `WINDOWS_CERTIFICATE`, `WINDOWS_CERTIFICATE_PASSWORD` | Windows Authenticode code signing certificate and password |
| `APPLE_CERTIFICATE`, `APPLE_CERTIFICATE_PASSWORD`, `APPLE_SIGNING_IDENTITY` | macOS Developer ID Application certificate and signing identity |
| `APPLE_ID`, `APPLE_PASSWORD`, `APPLE_TEAM_ID` | Apple notarization credentials for macOS `.dmg` / `.app` bundles |
| `TAURI_SIGNING_PRIVATE_KEY`, `TAURI_SIGNING_PRIVATE_KEY_PASSWORD` | Tauri updater signing keypair |

See also: [docs/SECURITY.md](SECURITY.md) and [SECURITY.md](../SECURITY.md).
