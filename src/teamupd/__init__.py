"""Team Up v0.8.x — Lean local-first multi-agent orchestrator daemon with U1 workbench, graceful reload, multi-artifact acceptance, control-plane signal fidelity, and pluggable CLI adapters."""
from __future__ import annotations

import os
from pathlib import Path

VERSION = "0.8.3"
DEPLOYMENT_ID = f"TEAMUP-V{VERSION.replace('.', '')}-LOCAL"
DEFAULT_PORT = 8766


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
