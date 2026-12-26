"""Stage bundled engine sources, generate integrity manifest, and prepare the Tauri sidecar binary."""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
INTEGRITY_FILENAME = "INTEGRITY.json"
INTEGRITY_SCHEMA = "teamup.integrity.v1"
STUB_SIDECAR_BYTES = b"#!/bin/sh\n# Stub sidecar for cargo check/test\nexit 0\n"
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
IGNORE_PATTERNS = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store")
STAGE_DIRS = (
    ("src/teamupd", "src/teamupd"),
    ("src/trisession", "src/trisession"),
    ("window/kimi_vendor", "window/kimi_vendor"),
    ("scripts/teamup_cli.py", "scripts/teamup_cli.py"),
    ("SKILL.md", "SKILL.md"),
)


def bundled_engine_dir(root: Path = ROOT) -> Path:
    return Path(root) / "desktop" / "src-tauri" / "bundled-engine"


def sidecar_runtime_filename(triple: str) -> str:
    return "teamupd-sidecar.exe" if "windows" in triple else "teamupd-sidecar"


def _is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction) and is_junction():
        return True
    if os.name == "nt":
        try:
            attrs = getattr(os.lstat(path), "st_file_attributes", 0)
        except OSError:
            return False
        if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    return False


def _assert_no_symlinks(path: Path) -> None:
    if _is_reparse_or_symlink(path):
        raise ValueError(f"Symlink or junction not allowed: {path}")
    if path.is_dir():
        for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
            current = Path(dirpath)
            for name in dirnames:
                candidate = current / name
                if _is_reparse_or_symlink(candidate):
                    raise ValueError(f"Symlink or junction directory not allowed: {candidate}")
            for name in filenames:
                candidate = current / name
                if _is_reparse_or_symlink(candidate):
                    raise ValueError(f"Symlink or junction file not allowed: {candidate}")


def sha256_file(path: Path) -> str:
    if _is_reparse_or_symlink(path):
        raise ValueError(f"Symlink or junction not allowed during hashing: {path}")
    if not path.is_file():
        raise FileNotFoundError(f"Expected regular file for hashing: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _extract_version_from_init(init_path: Path) -> str | None:
    if not init_path.is_file() or _is_reparse_or_symlink(init_path):
        return None
    tree = ast.parse(init_path.read_text(encoding="utf-8-sig"), filename=str(init_path))
    found: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in {"__version__", "VERSION"}:
                    found[target.id] = node.value.value
    return found.get("__version__") or found.get("VERSION")


def read_engine_version(root: Path = ROOT) -> str:
    for base in (Path(root), Path(__file__).resolve().parents[1]):
        version = _extract_version_from_init(base / "src" / "teamupd" / "__init__.py")
        if version:
            return version
    raise RuntimeError("Could not resolve teamupd version from src/teamupd/__init__.py")


def _validate_rel_posix_path(rel_path: str) -> None:
    if not rel_path or rel_path == INTEGRITY_FILENAME:
        raise ValueError(f"Invalid manifest file path: {rel_path!r}")
    if "\\" in rel_path or rel_path.startswith("/") or "\x00" in rel_path:
        raise ValueError(f"Unsafe manifest file path: {rel_path!r}")
    parts = rel_path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"Path traversal or empty segment in manifest path: {rel_path!r}")
    if ":" in parts[0]:
        raise ValueError(f"Drive-prefixed path not permitted in manifest: {rel_path!r}")


def collect_engine_file_hashes(engine_dir: Path) -> dict[str, str]:
    engine_dir = Path(engine_dir)
    if _is_reparse_or_symlink(engine_dir) or not engine_dir.is_dir():
        raise FileNotFoundError(f"Bundled engine directory missing or invalid: {engine_dir}")
    _assert_no_symlinks(engine_dir)

    hashes: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(engine_dir, followlinks=False):
        dirnames.sort()
        filenames.sort()
        current = Path(dirpath)
        for name in filenames:
            file_path = current / name
            if _is_reparse_or_symlink(file_path):
                raise ValueError(f"Symlink or junction file not allowed in bundled engine: {file_path}")
            rel_posix = file_path.relative_to(engine_dir).as_posix()
            if rel_posix == INTEGRITY_FILENAME:
                continue
            _validate_rel_posix_path(rel_posix)
            hashes[rel_posix] = sha256_file(file_path)
    return dict(sorted(hashes.items()))


def build_integrity_manifest(
    engine_dir: Path,
    sidecar_path: Path,
    triple: str,
    *,
    stub: bool,
    root: Path = ROOT,
) -> dict[str, object]:
    files = collect_engine_file_hashes(engine_dir)
    sidecar_sha256 = sha256_file(sidecar_path)
    return {
        "schema": INTEGRITY_SCHEMA,
        "version": read_engine_version(root),
        "sidecar": {
            "filename": sidecar_runtime_filename(triple),
            "sha256": sidecar_sha256,
            "stub": bool(stub),
        },
        "files": files,
    }


def serialize_integrity_manifest(manifest: dict[str, object]) -> bytes:
    payload = json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    return payload.encode("utf-8")


def write_integrity_manifest(
    engine_dir: Path,
    sidecar_path: Path,
    triple: str,
    *,
    stub: bool,
    root: Path = ROOT,
) -> Path:
    engine_dir = Path(engine_dir)
    engine_dir.mkdir(parents=True, exist_ok=True)
    manifest = build_integrity_manifest(engine_dir, sidecar_path, triple, stub=stub, root=root)
    manifest_path = engine_dir / INTEGRITY_FILENAME
    if _is_reparse_or_symlink(manifest_path):
        raise ValueError(f"Refusing to overwrite symlink or junction manifest: {manifest_path}")
    manifest_path.write_bytes(serialize_integrity_manifest(manifest))
    return manifest_path


def verify_bundle(
    triple: str,
    root: Path = ROOT,
    *,
    require_real_sidecar: bool = False,
) -> dict[str, object]:
    root = Path(root)
    engine_dir = bundled_engine_dir(root)
    if _is_reparse_or_symlink(engine_dir) or not engine_dir.is_dir():
        raise ValueError(f"Bundled engine directory missing or invalid: {engine_dir}")
    _assert_no_symlinks(engine_dir)

    manifest_path = engine_dir / INTEGRITY_FILENAME
    if _is_reparse_or_symlink(manifest_path) or not manifest_path.is_file():
        raise ValueError(f"Integrity manifest missing or invalid: {manifest_path}")

    raw_bytes = manifest_path.read_bytes()
    if b"\r" in raw_bytes:
        raise ValueError(f"Integrity manifest must use pure LF line endings: {manifest_path}")
    try:
        manifest = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid JSON in {manifest_path}: {exc}") from exc

    if not isinstance(manifest, dict):
        raise ValueError("Integrity manifest root must be a JSON object")
    if manifest.get("schema") != INTEGRITY_SCHEMA:
        raise ValueError(f"Unsupported integrity manifest schema: {manifest.get('schema')!r}")
    version = manifest.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError("Integrity manifest version must be a non-empty string")

    sidecar = manifest.get("sidecar")
    if not isinstance(sidecar, dict):
        raise ValueError("Integrity manifest missing 'sidecar' object")
    expected_filename = sidecar_runtime_filename(triple)
    if sidecar.get("filename") != expected_filename:
        raise ValueError(
            f"Integrity manifest sidecar filename mismatch: expected {expected_filename!r}, got {sidecar.get('filename')!r}"
        )
    expected_sidecar_sha = sidecar.get("sha256")
    if not isinstance(expected_sidecar_sha, str) or not _SHA256_HEX_RE.match(expected_sidecar_sha):
        raise ValueError("Integrity manifest sidecar.sha256 must be 64 lowercase hex characters")
    is_stub = sidecar.get("stub")
    if not isinstance(is_stub, bool):
        raise ValueError("Integrity manifest sidecar.stub must be a boolean")
    if require_real_sidecar and is_stub:
        raise ValueError("Real sidecar required (--require-real-sidecar), but manifest records stub=true")

    sidecar_path = sidecar_output_path(triple, root)
    if _is_reparse_or_symlink(sidecar_path) or not sidecar_path.is_file():
        raise ValueError(f"Sidecar binary missing or invalid: {sidecar_path}")
    actual_sidecar_sha = sha256_file(sidecar_path)
    if actual_sidecar_sha != expected_sidecar_sha:
        raise ValueError(
            f"Sidecar binary SHA-256 mismatch for {sidecar_path}: expected {expected_sidecar_sha}, got {actual_sidecar_sha}"
        )
    if require_real_sidecar and sidecar_path.read_bytes() == STUB_SIDECAR_BYTES:
        raise ValueError("Real sidecar required (--require-real-sidecar), but sidecar binary is a stub placeholder")

    expected_files = manifest.get("files")
    if not isinstance(expected_files, dict):
        raise ValueError("Integrity manifest missing 'files' mapping")
    for rel_path, expected_hex in expected_files.items():
        if not isinstance(rel_path, str):
            raise ValueError("Integrity manifest file key must be a string")
        _validate_rel_posix_path(rel_path)
        if not isinstance(expected_hex, str) or not _SHA256_HEX_RE.match(expected_hex):
            raise ValueError(f"Invalid SHA-256 digest in manifest for {rel_path!r}")

    actual_files = collect_engine_file_hashes(engine_dir)
    expected_keys = set(expected_files.keys())
    actual_keys = set(actual_files.keys())

    missing = sorted(expected_keys - actual_keys)
    if missing:
        raise ValueError(f"Missing bundled engine file(s): {', '.join(missing)}")

    unexpected = sorted(actual_keys - expected_keys)
    if unexpected:
        raise ValueError(f"Unexpected extra file(s) in bundled engine: {', '.join(unexpected)}")

    mismatched = sorted(
        rel for rel in expected_keys if actual_files[rel] != expected_files[rel]
    )
    if mismatched:
        raise ValueError(f"Modified bundled engine file(s): {', '.join(mismatched)}")

    return manifest


def stage_bundled_engine(root: Path = ROOT) -> Path:
    root = Path(root)
    dest_root = bundled_engine_dir(root)
    if _is_reparse_or_symlink(dest_root):
        raise ValueError(f"Refusing to remove symlink or junction destination: {dest_root}")
    if dest_root.exists():
        shutil.rmtree(dest_root)
    dest_root.mkdir(parents=True, exist_ok=True)
    for rel_src, rel_dst in STAGE_DIRS:
        src = root / rel_src
        dst = dest_root / rel_dst
        if _is_reparse_or_symlink(src):
            raise ValueError(f"Symlink or junction bundle source not allowed: {src}")
        if src.is_dir():
            _assert_no_symlinks(src)
            shutil.copytree(src, dst, ignore=IGNORE_PATTERNS)
        elif src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        else:
            raise FileNotFoundError(f"Required bundle source missing: {src}")
    return dest_root


def detect_rust_target_triple() -> str:
    result = subprocess.run(
        ["rustc", "-vV"],
        capture_output=True,
        text=True,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    for line in result.stdout.splitlines():
        if line.startswith("host:"):
            triple = line.split(":", 1)[1].strip()
            if triple:
                return triple
    raise RuntimeError("Could not find 'host: <triple>' in rustc -vV output")


def sidecar_output_path(triple: str, root: Path = ROOT) -> Path:
    suffix = ".exe" if "windows" in triple else ""
    return Path(root) / "desktop" / "src-tauri" / "binaries" / f"teamupd-sidecar-{triple}{suffix}"


def write_stub_sidecar(dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(STUB_SIDECAR_BYTES)
    if os.name != "nt":
        dest.chmod(0o755)
    return dest


def build_sidecar(triple: str, root: Path = ROOT) -> Path:
    root = Path(root)
    sep = ";" if os.name == "nt" else ":"
    with tempfile.TemporaryDirectory(prefix="teamup-pyinstaller-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        dist_dir = tmp_path / "dist"
        work_dir = tmp_path / "build"
        spec_dir = tmp_path / "spec"
        cmd = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--onefile",
            "--name",
            "teamupd-sidecar",
            "--distpath",
            str(dist_dir),
            "--workpath",
            str(work_dir),
            "--specpath",
            str(spec_dir),
            "--paths",
            str(root / "src"),
            "--add-data",
            f"{root / 'window' / 'kimi_vendor'}{sep}window/kimi_vendor",
            "--add-data",
            f"{root / 'src' / 'trisession' / 'verifier_vite_bridge.cjs'}{sep}trisession",
            "--add-data",
            f"{root / 'SKILL.md'}{sep}.",
            "--collect-submodules",
            "teamupd",
            "--collect-submodules",
            "trisession",
        ]
        if os.name == "nt":
            cmd.append("--noconsole")
        cmd.append(str(root / "scripts" / "sidecar_entry.py"))
        subprocess.run(
            cmd,
            cwd=root,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        built_name = "teamupd-sidecar.exe" if os.name == "nt" else "teamupd-sidecar"
        built = dist_dir / built_name
        if not built.is_file():
            raise FileNotFoundError(f"PyInstaller output not found: {built}")
        dest = sidecar_output_path(triple, root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(built, dest)
        if os.name != "nt":
            dest.chmod(0o755)
        return dest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", help="Rust target triple override (default: rustc -vV host)")
    parser.add_argument(
        "--require-real-sidecar",
        action="store_true",
        help="Fail verification if sidecar manifest indicates a stub binary",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--stub-sidecar", action="store_true", help="Write placeholder sidecar binary")
    mode.add_argument("--build-sidecar", action="store_true", help="Build sidecar via PyInstaller")
    mode.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify staged bundled-engine/INTEGRITY.json and sidecar binary without rebuilding",
    )
    args = parser.parse_args(argv)

    if args.require_real_sidecar and args.stub_sidecar:
        parser.error("--require-real-sidecar cannot be combined with --stub-sidecar")

    triple = args.target or detect_rust_target_triple()
    if args.verify_only:
        try:
            manifest = verify_bundle(
                triple,
                ROOT,
                require_real_sidecar=args.require_real_sidecar,
            )
        except (ValueError, FileNotFoundError) as exc:
            print(f"Bundle integrity verification failed: {exc}", file=sys.stderr)
            return 1
        files_count = len(manifest["files"]) if isinstance(manifest.get("files"), dict) else 0
        print(f"Verified bundle integrity ({files_count} files, sidecar={sidecar_output_path(triple, ROOT)})")
        return 0

    staged = stage_bundled_engine(ROOT)
    engine_dir = staged if isinstance(staged, Path) else bundled_engine_dir(ROOT)
    dest = sidecar_output_path(triple, ROOT)
    if args.stub_sidecar:
        write_stub_sidecar(dest)
    else:
        dest = build_sidecar(triple, ROOT)
    manifest_path = write_integrity_manifest(
        engine_dir,
        dest,
        triple,
        stub=args.stub_sidecar,
        root=ROOT,
    )
    print(f"Prepared sidecar: {dest}")
    print(f"Generated integrity manifest: {manifest_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
