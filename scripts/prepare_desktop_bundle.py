"""Stage bundled engine sources and prepare the Tauri sidecar binary."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
IGNORE_PATTERNS = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store")
STAGE_DIRS = (
    ("src/teamupd", "src/teamupd"),
    ("src/trisession", "src/trisession"),
    ("window/kimi_vendor", "window/kimi_vendor"),
    ("scripts/teamup_cli.py", "scripts/teamup_cli.py"),
    ("SKILL.md", "SKILL.md"),
)


def stage_bundled_engine(root: Path = ROOT) -> Path:
    root = Path(root)
    dest_root = root / "desktop" / "src-tauri" / "bundled-engine"
    if dest_root.exists():
        shutil.rmtree(dest_root)
    dest_root.mkdir(parents=True, exist_ok=True)
    for rel_src, rel_dst in STAGE_DIRS:
        src = root / rel_src
        dst = dest_root / rel_dst
        if src.is_dir():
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
    dest.write_bytes(b"#!/bin/sh\n# Stub sidecar for cargo check/test\nexit 0\n")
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
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--stub-sidecar", action="store_true", help="Write placeholder sidecar binary")
    mode.add_argument("--build-sidecar", action="store_true", help="Build sidecar via PyInstaller")
    args = parser.parse_args(argv)

    stage_bundled_engine(ROOT)
    triple = args.target or detect_rust_target_triple()
    dest = sidecar_output_path(triple, ROOT)
    if args.stub_sidecar:
        write_stub_sidecar(dest)
    else:
        dest = build_sidecar(triple, ROOT)
    print(f"Prepared sidecar: {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
