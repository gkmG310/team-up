"""Team Up v0.8.x — Lean local-first multi-agent orchestrator daemon with U1 workbench, graceful reload, multi-artifact acceptance, control-plane signal fidelity, and pluggable CLI adapters."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys
import sysconfig

VERSION = "0.9.2"
DEPLOYMENT_ID = f"TEAMUP-V{VERSION.replace('.', '')}-LOCAL"
DEFAULT_PORT = 8766


def resolve_python_executable() -> str:
    """Return a real Python interpreter path even when running inside a frozen PyInstaller sidecar."""
    if not getattr(sys, "frozen", False):
        return sys.executable
    for candidate in ("python3", "python"):
        found = shutil.which(candidate)
        if found:
            return found
    return sys.executable


def _has_runtime_assets(root: Path) -> bool:
    return (
        (root / "window" / "kimi_vendor").is_dir()
        or (root / "scripts" / "teamup_cli.py").is_file()
    )


def resolve_runtime_root() -> Path:
    """Resolve the runtime root containing window/kimi_vendor, scripts/teamup_cli.py, and SKILL.md."""
    is_frozen = bool(getattr(sys, "frozen", False))
    meipass = getattr(sys, "_MEIPASS", None)
    if is_frozen:
        if meipass:
            meipass_path = Path(meipass)
            if _has_runtime_assets(meipass_path):
                return meipass_path
        exe_dir = Path(sys.executable).resolve().parent
        if _has_runtime_assets(exe_dir):
            return exe_dir

    env_root = str(os.environ.get("TEAMUP_RUNTIME_ROOT") or "").strip()
    if env_root:
        env_path = Path(env_root).expanduser()
        if _has_runtime_assets(env_path):
            return env_path
    if meipass:
        meipass_path = Path(meipass)
        if _has_runtime_assets(meipass_path):
            return meipass_path

    source_root = Path(__file__).resolve().parents[2]
    if _has_runtime_assets(source_root):
        return source_root

    candidates: list[Path] = []
    data_path = sysconfig.get_path("data")
    if data_path:
        candidates.append(Path(data_path) / "share" / "team-up")
    if sys.prefix:
        candidates.append(Path(sys.prefix) / "share" / "team-up")

    for candidate in candidates:
        if _has_runtime_assets(candidate) or (candidate / "SKILL.md").is_file():
            return candidate
    return source_root


def _resolve_default_data_root() -> Path:
    env_root = str(os.environ.get("TEAMUP_DATA_ROOT") or "").strip()
    if env_root:
        return Path(env_root).expanduser()
    legacy_win = Path(r"D:\Teamup\data")
    if os.name == "nt" and legacy_win.exists():
        return legacy_win
    return Path.home() / ".teamup" / "data"


DEFAULT_DATA_ROOT = _resolve_default_data_root()
# Core built-in roles kept for backwards compatibility; dynamic role validation uses `adapters.get_registry()`.
SUPPORTED_ROLES = ("codex", "antigravity", "opencode", "kimicode", "zcode", "dsh")
BUILTIN_PULL_ROLES = ("kimiwork", "geminiweb")
ALL_ROLES = SUPPORTED_ROLES + BUILTIN_PULL_ROLES
