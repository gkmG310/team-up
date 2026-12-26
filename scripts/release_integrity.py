"""Zero-dependency cryptographic release checksum, signing, and verification CLI."""
from __future__ import annotations

import argparse
from collections.abc import Mapping
import csv
import hashlib
import hmac
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parents[1]
NAMESPACE = "teamup-release"
SIGNER_IDENTITY = "release@team-up"
DEFAULT_ALLOWED_SIGNERS = REPO_ROOT / "packaging" / "allowed_signers"
ARTIFACT_SUFFIXES = (".exe", ".msi", ".dmg", ".app.tar.gz", ".whl", ".tar.gz")
_CHECKSUM_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})  (.+)$")
_CHUNK_SIZE = 65536


def is_release_artifact(path: Path) -> bool:
    """Return True if path is a supported release binary/archive artifact."""
    if path.is_symlink() or not path.is_file():
        return False
    lower = path.name.lower()
    if lower == "sha256sums.txt" or lower.endswith(".sig") or lower.endswith("-src.tar.gz"):
        return False
    return any(lower.endswith(suffix) for suffix in ARTIFACT_SUFFIXES)


def sha256_file(path: Path) -> str:
    """Return lowercase hex SHA-256 digest for a file."""
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def generate_checksums(artifact_dir: Path, out_path: Path) -> list[tuple[str, str]]:
    """Hash all supported release artifacts in artifact_dir into canonical LF SHA256SUMS.txt."""
    artifact_dir = Path(artifact_dir)
    out_path = Path(out_path)
    if not artifact_dir.is_dir():
        raise ValueError(f"Artifact directory does not exist: {artifact_dir}")

    out_resolved = out_path.resolve()
    candidates: list[Path] = []
    for entry in sorted(artifact_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_file():
            continue
        if entry.resolve() == out_resolved:
            continue
        if is_release_artifact(entry):
            candidates.append(entry)

    if not candidates:
        raise ValueError(f"No release artifacts found in {artifact_dir}")

    rows: list[tuple[str, str]] = []
    for artifact in candidates:
        rows.append((sha256_file(artifact), artifact.name))

    content = "".join(f"{digest}  {name}\n" for digest, name in rows)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(content.encode("utf-8"))
    return rows


def _restrict_key_permissions(path: Path) -> None:
    if os.name != "nt":
        os.chmod(path, 0o600)
        return
    principal = ""
    whoami = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if whoami.returncode == 0:
        whoami_text = (whoami.stdout or b"").decode("utf-8", errors="replace")
        for row in csv.reader(whoami_text.splitlines()):
            if len(row) >= 2 and row[1].startswith("S-1-"):
                principal = f"*{row[1]}"
                break
    if not principal:
        user = os.environ.get("USERNAME", "").strip()
        domain = os.environ.get("USERDOMAIN", "").strip()
        principal = f"{domain}\\{user}" if domain and user else user
    if principal:
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{principal}:(F)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def _secure_unlink(path: Path) -> None:
    try:
        if path.is_file():
            size = path.stat().st_size
            if size > 0:
                with path.open("r+b") as handle:
                    handle.write(b"\x00" * size)
                    handle.flush()
    except OSError:
        pass
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def sign_file(
    file_path: Path,
    key_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Sign file_path with OpenSSH Ed25519 key via ssh-keygen -Y sign, producing <file>.sig."""
    target = Path(file_path)
    if not target.is_file():
        raise ValueError(f"File to sign does not exist: {target}")

    env_map = os.environ if env is None else env
    temp_key_path: Path | None = None
    resolved_key: Path | None = None

    if key_path is not None:
        resolved_key = Path(key_path).expanduser()
    else:
        env_key_file = env_map.get("TEAMUP_RELEASE_SIGNING_KEY_FILE", "").strip()
        if env_key_file:
            resolved_key = Path(env_key_file).expanduser()

    try:
        if resolved_key is not None:
            if not resolved_key.is_file():
                raise ValueError(f"Signing private key file not found: {resolved_key}")
            signing_key = resolved_key
        else:
            raw_key = env_map.get("TEAMUP_RELEASE_SIGNING_KEY", "")
            normalized = raw_key.replace("\r\n", "\n").replace("\r", "\n").strip()
            if not normalized:
                raise ValueError(
                    "No signing key provided. Pass --key, set TEAMUP_RELEASE_SIGNING_KEY_FILE, "
                    "or set TEAMUP_RELEASE_SIGNING_KEY."
                )
            fd, tmp_name = tempfile.mkstemp(prefix="teamup-release-key-", suffix=".key")
            temp_key_path = Path(tmp_name)
            try:
                if os.name != "nt":
                    os.fchmod(fd, 0o600)
                os.close(fd)
                _restrict_key_permissions(temp_key_path)
                temp_key_path.write_bytes((normalized + "\n").encode("utf-8"))
            except BaseException:
                _secure_unlink(temp_key_path)
                temp_key_path = None
                raise
            signing_key = temp_key_path

        sig_path = Path(f"{target}.sig")
        prior_sig_bytes: bytes | None = sig_path.read_bytes() if sig_path.is_file() else None
        try:
            if sig_path.exists():
                sig_path.unlink()

            result = subprocess.run(
                [
                    "ssh-keygen",
                    "-Y",
                    "sign",
                    "-f",
                    str(signing_key),
                    "-n",
                    NAMESPACE,
                    str(target),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or b"").decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"ssh-keygen -Y sign failed (exit {result.returncode}): {detail}")
            if not sig_path.is_file():
                raise RuntimeError(f"Expected signature file was not created: {sig_path}")
            sig_raw = sig_path.read_bytes()
            if b"\r" in sig_raw:
                sig_path.write_bytes(sig_raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n"))
            return sig_path
        except BaseException:
            if prior_sig_bytes is not None:
                try:
                    sig_path.write_bytes(prior_sig_bytes)
                except OSError:
                    pass
            raise
    finally:
        if temp_key_path is not None:
            _secure_unlink(temp_key_path)


def _resolve_checksums_path(artifact_dir: Path, checksums_path: Path | None) -> Path:
    if checksums_path is None:
        return artifact_dir / "SHA256SUMS.txt"
    candidate = Path(checksums_path)
    if not candidate.is_absolute():
        inside = artifact_dir / candidate
        if inside.is_file():
            return inside
    return candidate


def _validate_safe_filename(filename: str) -> None:
    if (
        not filename
        or filename != filename.strip()
        or "\x00" in filename
        or "/" in filename
        or "\\" in filename
        or filename in {".", ".."}
        or Path(filename).name != filename
    ):
        raise ValueError(f"Unsafe artifact filename in checksums manifest: {filename!r}")


def verify_release(
    artifact_dir: Path,
    checksums_path: Path | None = None,
    allowed_signers: Path | None = None,
    *,
    require_signature: bool = False,
) -> list[str]:
    """Verify SHA256SUMS.txt hashes and (when present or required) OpenSSH Ed25519 signature."""
    base_dir = Path(artifact_dir)
    if not base_dir.is_dir():
        raise ValueError(f"Artifact directory does not exist: {base_dir}")

    manifest_path = _resolve_checksums_path(base_dir, checksums_path)
    if not manifest_path.is_file():
        raise ValueError(f"Checksums file does not exist: {manifest_path}")

    raw_bytes = manifest_path.read_bytes()
    if not raw_bytes.strip():
        raise ValueError(f"Checksums file is empty: {manifest_path}")

    sig_path = Path(f"{manifest_path}.sig")
    if sig_path.is_file() or require_signature:
        if not sig_path.is_file():
            raise ValueError(f"Required signature file does not exist: {sig_path}")
        signers_path = DEFAULT_ALLOWED_SIGNERS if allowed_signers is None else Path(allowed_signers)
        if not signers_path.is_file() or not signers_path.read_text(encoding="utf-8").strip():
            raise ValueError(f"Allowed signers file is missing or empty: {signers_path}")
        result = subprocess.run(
            [
                "ssh-keygen",
                "-Y",
                "verify",
                "-f",
                str(signers_path),
                "-I",
                SIGNER_IDENTITY,
                "-n",
                NAMESPACE,
                "-s",
                str(sig_path),
            ],
            input=raw_bytes,
            capture_output=True,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or b"").decode("utf-8", errors="replace").strip()
            raise ValueError(f"Signature verification failed: {detail}")

    try:
        manifest_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Checksums file is not valid UTF-8: {exc}") from exc

    base_resolved = base_dir.resolve()
    verified: list[str] = []
    seen: set[str] = set()

    for line_no, raw_line in enumerate(manifest_text.splitlines(), 1):
        if not raw_line:
            continue
        match = _CHECKSUM_LINE_RE.match(raw_line)
        if not match:
            raise ValueError(f"Malformed checksum line {line_no} in {manifest_path.name}")
        expected_digest, filename = match.group(1).lower(), match.group(2)
        _validate_safe_filename(filename)
        norm_name = os.path.normcase(filename)
        if norm_name in seen:
            raise ValueError(f"Duplicate entry in checksums manifest: {filename}")
        seen.add(norm_name)

        candidate = base_dir / filename
        if candidate.is_symlink():
            raise ValueError(f"Symlink artifact rejected in checksums manifest: {filename}")
        resolved = candidate.resolve()
        if resolved.parent != base_resolved:
            raise ValueError(f"Path traversal detected for checksum entry: {filename}")
        if not resolved.is_file():
            raise ValueError(f"Missing release artifact referenced in checksums: {filename}")

        actual_digest = sha256_file(resolved)
        if not hmac.compare_digest(actual_digest.lower(), expected_digest):
            raise ValueError(
                f"SHA-256 mismatch for {filename}: expected {expected_digest}, got {actual_digest}"
            )
        verified.append(filename)

    if not verified:
        raise ValueError(f"No checksum entries found in {manifest_path}")

    return verified


def is_inside_git_repo(path: Path) -> bool:
    """Return True if path or any of its parent directories contains a .git entry."""
    resolved = Path(path).expanduser().resolve()
    for candidate in (resolved, *resolved.parents):
        if (candidate / ".git").exists():
            return True
    return False


def generate_keypair(out_dir: Path) -> tuple[Path, Path, str]:
    """Generate an offline Ed25519 signing keypair outside any git repository."""
    target_dir = Path(out_dir).expanduser().resolve()
    if is_inside_git_repo(target_dir):
        raise ValueError(f"Refusing to generate signing keypair inside a git repository: {target_dir}")

    target_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(target_dir, 0o700)

    priv_key = target_dir / "teamup_release_ed25519"
    pub_key = target_dir / "teamup_release_ed25519.pub"
    if priv_key.exists() or pub_key.exists():
        raise FileExistsError(f"Signing key already exists in {target_dir}; refusing to overwrite.")

    result = subprocess.run(
        [
            "ssh-keygen",
            "-t",
            "ed25519",
            "-N",
            "",
            "-C",
            SIGNER_IDENTITY,
            "-f",
            str(priv_key),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"ssh-keygen failed (exit {result.returncode}): {detail}")
    if not priv_key.is_file() or not pub_key.is_file():
        raise RuntimeError(f"Expected keypair files were not created in {target_dir}")

    _restrict_key_permissions(priv_key)

    pub_tokens = pub_key.read_text(encoding="utf-8").strip().split()
    if len(pub_tokens) < 2 or pub_tokens[0] != "ssh-ed25519":
        raise RuntimeError(f"Unexpected public key format in {pub_key}")

    allowed_line = f"{SIGNER_IDENTITY} {pub_tokens[0]} {pub_tokens[1]}"
    return priv_key, pub_key, allowed_line


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_checksums = subparsers.add_parser("checksums", help="Generate canonical SHA256SUMS.txt")
    p_checksums.add_argument("--dir", required=True, type=Path, dest="artifact_dir")
    p_checksums.add_argument("--out", required=True, type=Path, dest="out_path")

    p_sign = subparsers.add_parser("sign", help="Sign SHA256SUMS.txt using OpenSSH Ed25519")
    p_sign.add_argument("--file", required=True, type=Path, dest="file_path")
    p_sign.add_argument("--key", type=Path, default=None, dest="key_path")

    p_verify = subparsers.add_parser("verify", help="Verify SHA256SUMS.txt hashes and optional signature")
    p_verify.add_argument("--dir", required=True, type=Path, dest="artifact_dir")
    p_verify.add_argument("--checksums", type=Path, default=None, dest="checksums_path")
    p_verify.add_argument(
        "--allowed-signers",
        type=Path,
        default=DEFAULT_ALLOWED_SIGNERS,
        dest="allowed_signers",
    )
    p_verify.add_argument("--require-signature", action="store_true", dest="require_signature")

    p_keygen = subparsers.add_parser("keygen", help="Generate offline Ed25519 keypair outside git repos")
    p_keygen.add_argument("--out-dir", required=True, type=Path, dest="out_dir")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "checksums":
            rows = generate_checksums(args.artifact_dir, args.out_path)
            print(f"Generated {args.out_path} ({len(rows)} artifact(s)).")
            return 0
        if args.command == "sign":
            sig_path = sign_file(args.file_path, args.key_path)
            print(f"Signed {args.file_path} -> {sig_path}")
            return 0
        if args.command == "verify":
            verified = verify_release(
                args.artifact_dir,
                args.checksums_path,
                args.allowed_signers,
                require_signature=args.require_signature,
            )
            print(f"Verified {len(verified)} artifact(s) successfully.")
            return 0
        if args.command == "keygen":
            priv_key, pub_key, allowed_line = generate_keypair(args.out_dir)
            print(f"Private key: {priv_key}")
            print(f"Public key:  {pub_key}")
            print("Add this line to packaging/allowed_signers:")
            print(allowed_line)
            return 0
    except (ValueError, FileExistsError, RuntimeError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
